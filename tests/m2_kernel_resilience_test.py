"""M2 tests use local storage and deterministic simulated provider responses."""
import asyncio
import json
import re
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
DATA = tempfile.TemporaryDirectory(prefix="stockhawk-m2-")
os.environ.update(DATA_DIR=DATA.name, SECRET_KEY="m2-fixture-secret-" + "x" * 40)

import httpx

from app import poller as POL
from app import restock_history as RH
from app import worker as W
from app.db import SessionLocal, auto_migrate
from app.models import Order, Task, TaskLog, User
from sqlalchemy import select


class KernelTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        auto_migrate()
        with SessionLocal.begin() as db:
            db.add(User(id=1, username="owner", password_hash="fixture", is_admin=True))
            db.flush()
            db.add(Task(id=1, user_id=1, plan_code="fixture-v1"))

    async def test_feed_heats_on_stock_change_and_backs_off_on_429(self):
        hub = POL.PollHub()
        feed = hub._feed("ovh-eu", "fixture-v1")
        wake1, wake2 = asyncio.Event(), asyncio.Event()
        feed.subs = {1: (20, wake1), 2: (30, wake2)}
        request = httpx.Request("GET", "https://eu.api.ovh.com/1.0/dedicated/server/datacenter/availabilities")
        response = lambda status: httpx.Response(200, request=request, json=[
            {"fqn": "fixture", "datacenters": [{"datacenter": "gra", "availability": status}]}
        ])
        client = AsyncMock()
        client.get.side_effect = [
            response("unavailable"), response("1H-low"),
            httpx.Response(429, request=request, headers={"Retry-After": "12"}),
        ]
        await feed.poll_once(client)
        self.assertEqual(feed.mode, "cruise")
        await feed.poll_once(client)
        self.assertEqual((feed.mode, feed.effective_interval()), ("hot", POL.MIN_POLL_INTERVAL))
        await feed.poll_once(client)
        self.assertEqual((feed.mode, feed.effective_interval(), feed.rate_limited_count), ("backoff", 12, 1))
        self.assertEqual((hub.logical_polls, hub.requests), (6, 3))
        self.assertEqual(hub.stats()[0]["mode"], "backoff")
        self.assertTrue(wake1.is_set() and wake2.is_set())

    async def run_known_order(self, task_id, catalog):
        plan = {"planCode": "fixture-v2", "invoiceName": "Fixture",
                "addonFamilies": [], "configurations": [{"name": "dedicated_datacenter", "values": ["gra"]}]}
        stock = [{"memory": "ram-32g", "storage": "2x512nvme", "datacenters": [("gra", "1H-low")],
                  "is_default": True, "orderable": True}]
        def feed(_task, _endpoint, _plan, _interval, event):
            event.set()
            return SimpleNamespace(data=stock, version=1, error=None, last_ms=2, last_ok=time.time())

        runner = W.TaskRunner(task_id)
        client = Mock()
        client.get.return_value = {"nichandle": "test", "ovhSubsidiary": "IE"}
        with patch.object(W, "get_catalog", return_value={"plans": {key: plan for key in catalog},
                                                         "addons": {}, "currency": "EUR"}), \
             patch.object(W, "load_creds", return_value=("ak", "as", "ck")), \
             patch.object(W.hub, "subscribe", side_effect=feed) as subscribe, \
             patch.object(W.E, "make_client", return_value=client), \
             patch.object(W.E, "live_stock", return_value=stock), \
             patch.object(W.E, "preview_cart", return_value=W.E.CheckoutResult("preview", cid="cart123")), \
             patch.object(W.E, "checkout", return_value=W.E.CheckoutResult("ordered", orderId=12345,
                          total=19.99, url="https://www.ovh.com/fixture")) as checkout, \
             patch.object(W.E, "wait_paid", side_effect=OSError("payment connection reset")), \
             patch.object(W, "fx_cny", return_value=""), patch.object(runner, "_send_card"), \
             patch.object(runner, "_notify") as notify:
            await asyncio.wait_for(runner.run(), timeout=3)
        return subscribe, checkout, notify

    async def test_payment_connection_error_preserves_known_order_and_cap(self):
        with SessionLocal.begin() as db:
            db.add(Task(id=2, user_id=1, plan_code="fixture-v2", enabled=True, dry_run=False,
                        auto_pay=True, any_config=True, max_orders=1))
        with patch.object(W, "PANEL_ORIGIN", "https://stockhawk.example"):
            subscribe, checkout, notify = await self.run_known_order(2, ["fixture-v2"])
        with SessionLocal() as db:
            task = db.get(Task, 2)
            order = db.scalars(select(Order).where(Order.task_id == 2)).one()
            markers = set(db.scalars(select(TaskLog.marker).where(TaskLog.task_id == 2)))
            self.assertEqual((task.orders_done, task.status), (1, "done"))
            self.assertEqual((order.order_id, order.kind, order.status, order.track_state),
                             ("12345", "order", "notPaid", "tracking"))
        checkout.assert_called_once()
        self.assertIn("ORDER_UNPAID", markers)
        self.assertNotIn("PENDING_CONFIRM", markers)
        payment = next(call for call in notify.call_args_list if call.args[0] == "ORDER_UNPAID")
        self.assertIn("/ovh/ovh-eu/orders/12345/payment", payment.args[1])
        self.assertIn("https://www.ovh.com/fixture", payment.args[1])
        self.assertEqual({url for _, url in payment.kwargs["card"].actions},
                         {"https://stockhawk.example/ovh/ovh-eu/orders/12345/payment", "https://www.ovh.com/fixture"})

    async def test_retired_item_isolated_without_stopping_an_eligible_order(self):
        selections = [{"planCode": code, "label": "Fixture", "type": "eco", "dcs": ["gra"]}
                      for code in ("fixture-v1", "fixture-v2")]
        with SessionLocal.begin() as db:
            db.add(Task(id=3, user_id=1, plan_code="fixture-v1", plan_items=json.dumps(selections),
                        enabled=True, dry_run=False, auto_pay=True, any_config=True, max_orders=1))
        subscribe, checkout, notify = await self.run_known_order(3, ["fixture-v2"])
        self.assertEqual([call.args[2] for call in subscribe.call_args_list], ["fixture-v2"])
        checkout.assert_called_once()
        self.assertEqual([call.args[0] for call in notify.call_args_list].count("PLAN_RETIRED"), 1)
        with SessionLocal() as db:
            task = db.get(Task, 3)
            self.assertEqual((task.status, task.orders_done, task.plan_code), ("done", 1, "fixture-v1"))

    async def test_adopt_successor_explicitly_rewrites_legacy_and_current_views(self):
        from fastapi.testclient import TestClient
        from app import main as M

        old = {"planCode": "fixture-v1", "label": "Fixture", "type": "eco", "dcs": ["gra"],
               "memory": "ram-32g-fixture-v1", "storage": "softraid-2x512nvme-fixture-v1"}
        with SessionLocal.begin() as db:
            db.add(Task(id=4, user_id=1, plan_code="fixture-v1", plan_items=json.dumps([old]), enabled=True))
        _subscribe, checkout, _notify = await self.run_known_order(4, ["fixture-v2"])
        checkout.assert_not_called()
        with SessionLocal() as db:
            task = db.get(Task, 4)
            self.assertEqual((task.status, task.enabled, task.plan_code), ("error", False, "fixture-v1"))

        M.app.dependency_overrides[M.require_user] = lambda: User(id=1, username="owner", is_admin=True)
        self.addCleanup(M.app.dependency_overrides.clear)
        client = TestClient(M.app)
        self.addCleanup(client.close)
        page = client.get("/tasks/4")
        self.assertIn('data-lifecycle="retired"', page.text)
        token = re.search(r'name="csrf"\s+value="([^"]+)"', page.text)[1]
        with patch.object(M, "get_catalog", return_value={"plans": {
            "fixture-v2": {"invoiceName": "Fixture"}}, "currency": "EUR"}):
            response = client.post("/tasks/4/adopt-successor", follow_redirects=False,
                headers={"Origin": "http://testserver"},
                data={"csrf": token, "old_plan": "fixture-v1", "new_plan": "fixture-v2", "restart": "0"})
        self.assertEqual((response.status_code, response.headers.get("location")), (303, "/tasks/4"))
        with SessionLocal() as db:
            task = db.get(Task, 4)
            self.assertEqual((task.plan_code, task.plan_codes, task.enabled), ("fixture-v2", "fixture-v2", False))
            self.assertEqual((task.memory, task.storage), ("ram-32g", "softraid-2x512nvme"))
            self.assertEqual(json.loads(task.plan_items)[0]["dcs"], ["gra"])
            self.assertIn("fixture-v2", json.loads(task.plan_configs))

    async def test_restock_closes_with_peak_and_excludes_stop(self):
        rec = RH.Recorder(1)
        plan = {"planCode": "fixture-v1", "label": "Fixture", "obj": {}, "dcs": ["gra"],
                "memory": "", "storage": "", "blocked": ""}
        now = time.time()
        with patch.object(RH.E, "live_stock", side_effect=lambda pc, obj, data, **kw: data):
            for seconds, status in ((0, "unavailable"), (2, "1H-low"), (5, "1H-high"),
                                    (15, "unavailable"), (18, "24H")):
                rec.observe(plan, True, [{"memory": "ram-32g", "storage": "2x512nvme",
                    "datacenters": [("gra", status)], "is_default": True}], now + seconds)
            await rec.flush()
        with SessionLocal() as db:
            stopped, closed = RH.read(db, 1)
        self.assertEqual((closed["availability"], closed["peak"], closed["duration_sec"]), ("1H-low", "1H-high", 13))
        self.assertEqual(closed["closed_at"], now + 15)
        self.assertEqual((stopped["closed_reason"], stopped["duration_sec"]), ("stopped", None))
        stats = RH.summarize([stopped, closed], ZoneInfo("Asia/Shanghai"))
        self.assertEqual((stats["count"], stats["median_sec"], stats["min_sec"], sum(stats["hourly"])), (2, 13, 13, 2))


if __name__ == "__main__":
    unittest.main()
