"""Account-watch baseline, state changes, and scoped deduplication."""
import datetime as dt
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SECRET_KEY", "fixture-only-" + "x" * 40)
DATA = tempfile.TemporaryDirectory(prefix="stockhawk-order-watch-")
os.environ["DATA_DIR"] = DATA.name

from app import order_watch as W
from app.db import SessionLocal, auto_migrate
from app.models import Credential, NotifySetting, Order, User
from app.security import enc


class Orders:
    def __init__(self):
        self.status = {101: "notPaid", 102: "checking"}
        self.followups = {}
        self.expiration = {}
        self.calls = []
        self.listing = None

    def get(self, path, **params):
        self.calls.append(path)
        if path == "/me/order":
            assert "date.from" in params
            return self.listing if self.listing is not None else list(self.status)
        parts = path.split("/")
        oid = int(parts[3])
        if len(parts) == 4:
            return {"expirationDate": self.expiration.get(oid)}
        if parts[4] == "status":
            return self.status[oid]
        if parts[4] == "followUp":
            return self.followups.get(oid, [])
        raise AssertionError(path)


class OrderWatchTest(unittest.TestCase):
    serial = 0

    def setUp(self):
        auto_migrate()
        OrderWatchTest.serial += 1
        self.uid = OrderWatchTest.serial
        with SessionLocal() as db:
            db.add(User(id=self.uid, username=f"fixture{self.uid}", password_hash="x"))
            db.flush()
            db.add(Credential(user_id=self.uid, endpoint="ovh-eu", app_key_enc=enc("a"),
                              app_secret_enc=enc("b"), consumer_key_enc=enc("c")))
            db.add(NotifySetting(user_id=self.uid, telegram_chat_id="1", telegram_token_enc=enc("fixture")))
            W.save_settings(db, self.uid, True, False)
            db.commit()
        self.client = Orders()
        self.now = 1_798_000_000.0
        self.sender = self.enterContext(patch.object(W, "send"))
        self.enterContext(patch.object(W.E, "make_client", return_value=self.client))
        self.enterContext(patch.object(W.time, "time", side_effect=lambda: self.now))

    def scan(self, advance=0):
        self.now += advance
        scope = next(scope for scope in W._scopes() if scope[0] == self.uid)
        W.scan_account(*scope)

    def test_baseline_grouped_events_and_missing_list(self):
        self.scan()
        self.sender.assert_not_called()
        self.client.followups[102] = [{"step": "VALIDATED", "status": "DONE"}]
        self.scan(65)
        self.assertEqual(self.sender.call_args.kwargs["data"]["orderIds"], ["102"])
        self.sender.reset_mock()

        self.client.status.update({101: "cancelled", 103: "notPaid"})
        self.scan(300)
        self.sender.assert_called_once()
        self.assertEqual(set(self.sender.call_args.kwargs["data"]["orderIds"]), {"101", "103"})
        self.sender.reset_mock()
        self.client.listing = []
        self.scan(300)
        self.client.listing = None
        self.scan(300)
        self.sender.assert_not_called()

    def test_local_order_uses_tracker_and_avoids_a_duplicate_payment_notice(self):
        with SessionLocal() as db:
            db.add(Order(user_id=self.uid, endpoint="ovh-eu", kind="order", order_id="101",
                         ovh_status="notPaid", track_state="tracking"))
            db.commit()
        self.scan()
        self.sender.assert_not_called()
        self.assertNotIn("/me/order/101/status", self.client.calls)
        with SessionLocal() as db:
            db.query(Order).filter_by(user_id=self.uid, order_id="101").one().ovh_status = "checking"
            db.commit()
        self.scan(301)
        self.sender.assert_not_called()

    def test_expired_order_is_opt_in(self):
        self.client.status = {105: "notPaid"}
        self.client.expiration[105] = dt.datetime.fromtimestamp(self.now + 10, dt.timezone.utc).isoformat()
        self.scan()
        self.scan(301)
        self.sender.assert_not_called()
        with SessionLocal() as db:
            W.save_settings(db, self.uid, True, True)
            db.commit()
        self.client.status[106] = "notPaid"
        self.client.expiration[106] = dt.datetime.fromtimestamp(self.now + 315, dt.timezone.utc).isoformat()
        self.scan(301)
        self.sender.reset_mock()
        self.scan(301)
        self.sender.assert_called_once()
        self.assertEqual(self.sender.call_args.kwargs["data"]["orderIds"], ["106"])


if __name__ == "__main__":
    unittest.main()
