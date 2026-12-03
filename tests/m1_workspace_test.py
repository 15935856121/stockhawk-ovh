"""M1 workspace contracts tested against StockHawk's fake OVH account."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
DATA = tempfile.TemporaryDirectory(prefix="stockhawk-m1-")
os.environ.update(DATA_DIR=DATA.name, SECRET_KEY="m1-fixture-secret-" + "x" * 40, DEFAULT_LANG="zh")

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import main as M
from app import ovh_engine as E
from app import server_aliases as SA
from app.db import SessionLocal, auto_migrate
from app.models import AppSetting, Credential, Order, Task, User
from app.security import enc
from tests.fake_account import FakeAccountOVH

DEDICATED = "ns3141592.ip-203-0-113.eu"
VPS = "vps-98a1c2d3.vps.ovh.net"
HEADERS = {"Origin": "http://testserver"}


class WorkspaceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        auto_migrate()
        with SessionLocal.begin() as db:
            db.add_all([User(id=1, username="owner", password_hash="fixture", is_admin=True),
                        User(id=2, username="legacy", password_hash="fixture")])
            db.flush()
            db.add(Credential(user_id=1, endpoint="ovh-eu", verified_at=dt.datetime.now(dt.timezone.utc),
                              app_key_enc=enc("ak"), app_secret_enc=enc("as"), consumer_key_enc=enc("ck")))
            db.add(AppSetting(key=SA.key(1, "ovh-eu", DEDICATED), value="Fixture alias"))
            db.add(Order(user_id=1, order_id="123456", plan_code="24rise01-v2", server_name=DEDICATED))
            for ident, user, kind in ((1, 1, "dry"), (2, 1, "notify"), (3, 1, "order"),
                                      (4, 1, "pay"), (5, 2, "dry")):
                row = Task(id=ident, user_id=user, name=kind, plan_code="24rise01-v2",
                           plan_label="RISE-1", dry_run=kind in ("dry", "notify"), auto_pay=kind == "pay",
                           notify_only=kind == "notify", plan_items=json.dumps([
                               {"planCode": "24rise01-v2", "type": "eco", "label": "RISE-1", "dcs": ["gra"],
                                "coupon": "FAMILY-COUPON", "waitForListing": True}
                           ]))
                db.add(row)

    def setUp(self):
        self.client = TestClient(M.app)
        M.app.dependency_overrides[M.require_user] = lambda: User(id=1, username="owner", is_admin=True)
        self.addCleanup(M.app.dependency_overrides.clear)
        self.addCleanup(self.client.close)
        token = re.search(r'name="csrf"\s+value="([^"]+)"', self.client.get("/account").text)
        self.assertIsNotNone(token)
        self.csrf = token[1]

    def post(self, path, data):
        return self.client.post(path, data={**data, "csrf": self.csrf}, headers=HEADERS, follow_redirects=False)

    def test_save_and_start_is_a_separate_submit_action(self):
        form = self.client.get("/tasks/new?plan=24rise01-v2").text
        self.assertEqual(form.count('button class="primary"'), 1)
        self.assertIn('name="start_now"', form)
        with patch.object(M.manager, "start") as start:
            response = self.post("/tasks/save", {"name": "new dry run", "endpoint": "ovh-eu", "pay_mode": "dry",
                    "plans_json": json.dumps([{"planCode": "24rise01-v2", "type": "eco"}]), "start_now": "1"})
            self.assertEqual(response.status_code, 303)
            start.assert_called_once_with(int(response.headers["location"].split("/")[-1]))

    def test_tasks_batch_and_import_export(self):
        page = self.client.get("/tasks")
        self.assertEqual(page.status_code, 200)
        self.assertIn("RISE-1", page.text)
        denied = self.client.post("/tasks/batch", data={"op": "stop_all"}, headers=HEADERS)
        self.assertEqual(denied.status_code, 403)
        with patch.object(M.manager, "start") as start, patch.object(M, "tg_status", return_value=(True, "")):
            response = self.post("/tasks/batch", {"op": "start_safe", "ids": ["1", "2", "3", "4", "5"]})
            self.assertEqual(response.headers["location"], "/tasks")
            self.assertEqual({call.args[0] for call in start.call_args_list}, {1, 2})
        export = self.client.get("/tasks/export?ids=4,5")
        self.assertEqual(export.status_code, 200)
        self.assertIn('filename="stockhawk-tasks.json"', export.headers["content-disposition"])
        self.assertNotIn("coupon", export.text)
        self.assertNotIn("FAMILY-COUPON", export.text)
        self.assertNotIn("user_id", export.text)
        batch = export.json()
        self.assertEqual(batch["schema"], "stockhawk.tasks.v1")
        self.assertEqual(len(batch["tasks"]), 1)
        self.assertEqual(batch["tasks"][0]["pay_mode"], "pay")
        self.assertTrue(batch["tasks"][0]["items"][0]["waitForListing"])
        with patch.object(M.manager, "start") as start:
            imported = self.post("/tasks/import", {"payload": json.dumps(batch)})
            self.assertEqual(imported.headers["location"], "/tasks")
            start.assert_not_called()
        with SessionLocal() as db:
            task = db.scalars(select(Task).order_by(Task.id.desc())).first()
            self.assertEqual((task.user_id, task.pay_mode, task.status, task.enabled), (1, "pay", "stopped", False))
        batch["tasks"][0]["items"][0]["planCode"] = "../../forbidden"
        self.assertGreaterEqual(self.post("/tasks/import", {"payload": json.dumps(batch)}).status_code, 400)

    def test_command_palette_uses_previously_viewed_vps_inventory(self):
        with patch.object(E, "make_client", return_value=FakeAccountOVH()):
            self.assertEqual(self.client.get("/ovh?section=vps").status_code, 200)
        with patch.object(E, "make_client", side_effect=AssertionError("palette cannot call OVH")):
            items = self.client.get("/api/cmdk").raise_for_status().json()["items"]
            self.assertTrue(any(row["url"].endswith("/" + VPS) for row in items))

    def test_fleet_and_command_palette(self):
        M.app.dependency_overrides.clear()
        self.assertEqual(self.client.get("/api/cmdk", follow_redirects=False).status_code, 401)
        M.app.dependency_overrides[M.require_user] = lambda: User(id=1, username="owner", is_admin=True)
        with patch.object(E, "make_client", return_value=FakeAccountOVH()):
            with self.client:
                page = self.client.get("/fleet")
                self.assertEqual(page.status_code, 200)
                self.assertIn("服务器资产", page.text)
                for _ in range(80):
                    fleet = self.client.get("/api/fleet").json()
                    if not fleet["loading"]:
                        break
                    time.sleep(.05)
                else:
                    self.fail("fleet did not finish loading")
                assets = {row["name"]: row for row in fleet["rows"]}
                self.assertEqual(assets[DEDICATED]["kind"], "dedicated")
                self.assertEqual(assets[VPS]["kind"], "vps")
                self.assertEqual(assets[DEDICATED]["alias"], "Fixture alias")
                old_entry = self.client.get("/servers", follow_redirects=False)
                self.assertEqual(old_entry.status_code, 303)
                self.assertTrue(old_entry.headers["location"].endswith("/comparison"))
            with patch.object(E, "make_client", side_effect=AssertionError("palette cannot call OVH")):
                index = self.client.get("/api/cmdk").raise_for_status().json()["items"]
                self.assertIn("Fixture alias", json.dumps(index))
                self.assertTrue(any(row["url"].endswith("/" + VPS) for row in index))


if __name__ == "__main__":
    unittest.main()
