"""Test vendor notification contracts, quiet hours and pinned webhook transport."""
import base64
import datetime as dt
import hashlib
import hmac
import os
import re
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
DATA = tempfile.TemporaryDirectory(prefix="stockhawk-m4-")
os.environ.update(DATA_DIR=DATA.name, SECRET_KEY="m4-fixture-secret-" + "x" * 40)

from app import netguard as NG, notify as N
from app.db import SessionLocal, auto_migrate
from app.models import NotifySetting, User
from app.security import enc


class ChannelsTest(unittest.TestCase):
    def test_native_shapes_signature_and_generic_compatibility(self):
        original = {"event": "ORDER_UNPAID", "category": "order", "categoryName": "Order alerts",
                    "lang": "en", "title": "Payment due", "text": "Review the order",
                    "link": "https://example.com/order", "ts": "2026-12-03T07:00:00Z", "data": {"id": 17}}
        hook = "https://alerts.example/ops"
        for adapter in ("generic", "bark", "feishu", "wecom", "discord", "ntfy"):
            with self.subTest(adapter=adapter):
                url, payload, headers = N.webhook_request(adapter, hook, original, "token-123", "P0", now=123)
                if adapter == "generic":
                    self.assertEqual((url, payload, headers), (hook, original, {}))
                elif adapter == "bark":
                    self.assertEqual(payload, {"title": original["title"], "body": original["text"], "group": "StockHawk",
                                               "level": "timeSensitive", "url": original["link"]})
                elif adapter == "feishu":
                    self.assertEqual((payload["msg_type"], payload["timestamp"]), ("interactive", "123"))
                    signature = base64.b64encode(hmac.digest(b"123\ntoken-123", b"", hashlib.sha256)).decode()
                    self.assertEqual(payload["sign"], signature)
                    self.assertEqual(payload["card"]["header"]["template"], "red")
                    self.assertEqual(payload["card"]["elements"][-1]["actions"][0]["url"], original["link"])
                elif adapter == "wecom":
                    self.assertEqual(payload, {"msgtype": "markdown", "markdown": {"content": "### Payment due\nReview the order"}})
                elif adapter == "discord":
                    self.assertEqual(payload["embeds"][0]["description"], original["text"])
                    self.assertIsInstance(payload["embeds"][0]["color"], int)
                else:
                    self.assertEqual(url, "https://alerts.example/")
                    self.assertEqual(payload["topic"], "ops")
                    self.assertEqual(headers, {"Authorization": "Bearer token-123", "Priority": "5"})
        self.assertEqual(original["data"], {"id": 17})

    def test_notification_form_persists_encrypted_format_secret_and_quiet_hours(self):
        from fastapi.testclient import TestClient
        from app import main as M
        from app.security import dec

        auto_migrate()
        with SessionLocal.begin() as db:
            db.add(User(id=2, username="fixture", password_hash="fixture", is_admin=True))
        M.app.dependency_overrides[M.require_user] = lambda: User(id=2, username="fixture", is_admin=True)
        self.addCleanup(M.app.dependency_overrides.clear)
        with TestClient(M.app) as client, patch.object(M, "check_url", return_value=None):
            initial = client.get("/notify")
            token = re.search(r'name="csrf"\s+value="([^"]+)"', initial.text)[1]
            response = client.post("/notify/save", headers={"Origin": "http://testserver"}, follow_redirects=False,
                data={"csrf": token, "webhook": "https://alerts.example/ops", "webhook_format": "ntfy",
                      "webhook_secret": "fixture-bearer-token", "quiet_present": "1", "quiet_enabled": "yes",
                      "quiet_start": "23:30", "quiet_end": "07:30"})
            self.assertEqual(response.status_code, 303)
            self.assertNotIn("fixture-bearer-token", client.get("/notify").text)
        with SessionLocal() as db:
            saved = db.get(NotifySetting, 2)
            self.assertEqual((saved.webhook_format, saved.quiet_enabled, saved.quiet_start, saved.quiet_end),
                             ("ntfy", True, "23:30", "07:30"))
            self.assertNotEqual(saved.webhook_secret_enc, "fixture-bearer-token")
            self.assertEqual(dec(saved.webhook_secret_enc), "fixture-bearer-token")

    def test_quiet_retains_urgent_delivery_and_test_at_midnight(self):
        auto_migrate()
        with SessionLocal.begin() as db:
            db.add(User(id=1, username="owner", password_hash="fixture", is_admin=True))
            db.flush()
            db.add(NotifySetting(user_id=1, webhook_url_enc=enc("https://alerts.example/ops"),
                     webhook_format="ntfy", webhook_secret_enc=enc("secret-456"),
                     telegram_token_enc=enc("123456789:fixture-token"), telegram_chat_id="42",
                     quiet_enabled=True, quiet_start="23:30", quiet_end="07:30"))
        for hm, expected in (("23:29", False), ("23:30", True), ("00:30", True), ("07:30", True), ("07:31", False)):
            self.assertEqual(N.in_quiet_hours(hm, "23:30", "07:30"), expected)
        events = []
        telegram = []
        def hook(url, payload, **kwargs):
            events.append((url, payload, kwargs))
            return type("Response", (), {"status_code": 200})()
        def bot(token, method, body, **kw):
            telegram.append(body)
            return {"message_id": 6}, ""
        with (patch.object(N, "_now", return_value=dt.datetime(2026, 12, 3, 0, 15, tzinfo=N.TZ)),
              patch.object(N, "post_json", side_effect=hook), patch.object(N, "tg_call", side_effect=bot)):
            self.assertEqual(N.send(1, "STOCK_FOUND", "available"), [])
            self.assertEqual(N.send_card(1, N.SAMPLE_CARD, ref="quiet-fixture"), [])
            self.assertEqual(N.send(1, "ORDER_STATUS_CHANGED", "ordinary change", force=True), [])
            self.assertEqual((events, telegram), ([], []))
            N.send(1, "ORDER_UNPAID", "manual payment needed")
            N.send(1, "SERVICE_HEALTH_CRIT", "server down")
            N.send(1, "PLAN_RETIRED", "model replaced")
            N.send_test(1, "stock")
        self.assertEqual(len(events), 4)
        self.assertFalse(telegram[0].get("disable_notification", False))
        self.assertTrue(telegram[2].get("disable_notification"))
        self.assertEqual(events[0][2]["headers"]["Authorization"], "Bearer secret-456")

    def test_webhook_cannot_send_priority_or_tokens_to_private_hosts(self):
        for endpoint in ("http://127.0.0.1/topic", "http://169.254.169.254/topic"):
            with self.assertRaises(NG.Blocked):
                NG.post_json(endpoint, {}, headers={"Authorization": "Bearer never-send", "Priority": "5"})


if __name__ == "__main__":
    unittest.main()
