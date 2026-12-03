"""M3 acceptance checks for service state, the cost ledger, and SSH public keys."""
import base64
from datetime import date
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
DATA = tempfile.TemporaryDirectory(prefix="stockhawk-m3-")
os.environ.update(DATA_DIR=DATA.name, SECRET_KEY="m3-fixture-secret-" + "x" * 40)

from app import fleet as FL
from app import service_watch as SW


class ServiceWatchTest(unittest.TestCase):
    def test_monthly_cost_and_thirty_day_cash_flow_use_currency_and_cycle(self):
        def row(name, endpoint, amount, currency, period, expiration, mode, **more):
            return {"name": name, "endpoint": endpoint, "period": period, "expiration": expiration,
                    "mode": mode, "url": "/servers/" + endpoint + "/" + name,
                    "price": {"amount": amount, "currency": currency, "duration": period}, **more}
        rows = [
            row("monthly", "ovh-eu", 10, "EUR", "P1M", "2026-12-09", "automatic"),
            row("annual", "ovh-eu", 144, "EUR", "P1Y", "2026-12-20", "manual"),
            row("cancelled", "ovh-eu", 120, "EUR", "P1M", "2026-12-22", "manual", cancelling=True),
            row("quarterly", "ovh-ca", 90, "CAD", "P3M", "2027-01-25", "automatic"),
        ]
        with patch.object(FL.FX, "rate_nowait", side_effect=lambda cur: {"rate": {"EUR": 8, "CAD": 5}[cur]}):
            ledger = FL.cost_ledger(rows, date(2026, 12, 3))
        self.assertEqual({(line["endpoint"], line["currency"]): line["monthly"] for line in ledger["monthly"]},
                         {("ovh-eu", "EUR"): 22, ("ovh-ca", "CAD"): 30})
        self.assertEqual(ledger["monthlyCny"], 326.0)
        self.assertEqual([(row["name"], row["amount"], row["mode"]) for row in ledger["upcoming"]],
                         [("monthly", 10, "automatic"), ("annual", 144, "manual")])

    def test_baseline_and_exact_expiration_tier_deduplication(self):
        current = {"kind": "dedicated", "name": "ns-fixture.example", "state": "ok",
                   "mode": "manual", "expiration": "2026-12-20", "cancelling": False,
                   "maintenance": ["101"], "throttled": False, "trafficCycle": "2027-01-01"}
        prefs = {"due": True, "health": True}
        state, alerts = SW.observe({}, current, date(2026, 12, 5), prefs)
        self.assertEqual(alerts, [])
        received = []
        for day in (6, 6, 13, 13, 17, 17, 19, 19):
            state, alerts = SW.observe(state, current, date(2026, 12, day), prefs)
            received.extend((alert.event, alert.tier) for alert in alerts)
        self.assertEqual(received, [("SERVICE_DUE_WARN", 14), ("SERVICE_DUE_WARN", 7),
                                    ("SERVICE_DUE_WARN", 3), ("SERVICE_DUE_URGENT", 1)])
        renewed = {**current, "expiration": "2027-01-20", "maintenance": ["101", "102"]}
        state, alerts = SW.observe(state, renewed, date(2027, 1, 6), prefs)
        self.assertEqual({event.event for event in alerts}, {"SERVICE_DUE_WARN", "SERVICE_MAINTENANCE"})
        dangerous = {**renewed, "state": "hacked", "throttled": True}
        state, alerts = SW.observe(state, dangerous, date(2027, 1, 6), prefs)
        self.assertEqual({event.event for event in alerts}, {"SERVICE_HEALTH_CRIT", "SERVICE_THROTTLED"})
        state, alerts = SW.observe(state, {**dangerous, "state": "ok"}, date(2027, 1, 6), prefs)
        self.assertEqual([event.event for event in alerts], ["SERVICE_RECOVERED"])

        state, alerts = SW.observe({}, {**current, "state": "hacked"}, date(2026, 12, 19), prefs)
        self.assertEqual([event.event for event in alerts], ["SERVICE_DUE_URGENT"])


class VaultTest(unittest.TestCase):
    def test_public_key_validation_and_four_operational_entry_points(self):
        from fastapi.testclient import TestClient
        from app import main as M, ssh_keys as SK, ovh_engine as E
        from app.db import SessionLocal, auto_migrate
        from app.models import User
        from tests.fake_account import FakeAccountOVH

        kind = b"ssh-ed25519"
        raw = len(kind).to_bytes(4, "big") + kind + (32).to_bytes(4, "big") + bytes(32)
        public = "ssh-ed25519 " + base64.b64encode(raw).decode()
        self.assertEqual(SK.parse_openssh_pubkey(public + " fixture")[0], public)
        self.assertTrue(SK.parse_openssh_pubkey(public)[2].startswith("SHA256:"))
        for bad in ("\n" + public, "ssh-rsa " + public.split()[1], "-----BEGIN OPENSSH PRIVATE KEY-----"):
            with self.assertRaises(ValueError):
                SK.parse_openssh_pubkey(bad)

        auto_migrate()
        with SessionLocal.begin() as db:
            db.add(User(id=1, username="owner", password_hash="fixture", is_admin=True))
        M.app.dependency_overrides[M.require_user] = lambda: User(id=1, username="owner", is_admin=True)
        self.addCleanup(M.app.dependency_overrides.clear)
        with TestClient(M.app) as client:
            token = re.search(r'name="csrf"\s+value="([^"]+)"', client.get("/account").text)[1]
            response = client.post("/account/ssh-keys", follow_redirects=False, headers={"Origin": "http://testserver"},
                data={"csrf": token, "label": "Vault hardware key", "public_key": public})
            self.assertEqual(response.status_code, 303)
            self.assertIn("Vault hardware key", client.get("/account").text)
            with patch.object(M, "_ovh_account_client", return_value=FakeAccountOVH()):
                dedicated = "/servers/ovh-eu/ns3141592.ip-203-0-113.eu"
                vps = "/vps/ovh-eu/vps-98a1c2d3.vps.ovh.net/maintenance"
                for path, targets in ((dedicated, ("#rescue-key", "#install-key")),
                                      (dedicated + "/installation", ("#install-key", "#advanced-key")),
                                      (vps, ("#vps-public-key",))):
                    page = client.get(path)
                    self.assertEqual(page.status_code, 200, path)
                    for target in targets:
                        self.assertIn(f'data-fill-target="{target}"', page.text, path)


if __name__ == "__main__":
    unittest.main()
