"""Release gates for storage migrations, inventory resilience, and owner security."""
import datetime as dt
import json
import os
import re
import sqlite3
import tarfile
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
DATA = tempfile.TemporaryDirectory(prefix="stockhawk-m5-")
os.environ.update(DATA_DIR=DATA.name, SECRET_KEY="m5-fixture-secret-" + "x" * 40)

import httpx
from sqlalchemy import func, select
from app import catalog as C
from app import hardware_compare as HW, restock_history as RH, server_aliases as SA, worker as W
from app.db import SessionLocal, auto_migrate
from app.models import AppSetting, AuditLog, Task, TaskLog, User


class StorageSecurityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        auto_migrate()
        with SessionLocal.begin() as db:
            db.add(User(id=1, username="owner", password_hash="fixture", is_admin=True))
            db.flush()
            db.add(Task(id=1, user_id=1, plan_code="fixture-v1"))

    def test_legacy_read_through_and_startup_migration(self):
        from app.models import HwMeasurement, RestockEpisode, ServerAlias
        endpoint, server, ip = "ovh-eu", "ns-storage.fixture", "203.0.113.50"
        ts = time.time()
        captured = "2026-12-03T02:00:00+00:00"
        event = {"time": ts, "plan": "fixture-v1", "model": "Fixture", "memory": "", "storage": "",
                 "dc": "gra", "availability": "1H-low"}
        reading = {"captured_at": captured, "ip": ip, "result": "upgrade", "hardware": {"ramGb": 64},
                   "states": {"ram": "upgrade"}}
        alias_key = SA.key(1, endpoint, server)
        hw_key = HW.measurement_key(1, endpoint, server)
        with SessionLocal.begin() as db:
            db.add_all([AppSetting(key=RH.key(1), value=json.dumps([event])),
                        AppSetting(key=alias_key,value="Legacy alias"),
                        AppSetting(key=hw_key,value=json.dumps(reading))])
        auto_migrate()
        auto_migrate()
        with SessionLocal.begin() as db:
            self.assertIsNone(db.get(AppSetting, RH.key(1)))
            self.assertIsNotNone(db.get(AppSetting, alias_key))
            self.assertIsNotNone(db.get(AppSetting, hw_key))
            self.assertEqual(db.scalar(select(func.count(RestockEpisode.id))), 1)
            self.assertEqual(RH.read(db, 1)[0]["time"], ts)
            self.assertEqual(SA.read(db, 1, endpoint, [server]), {server: "Legacy alias"})
            self.assertEqual(HW.read_measurement(db, 1, endpoint, server, ip), reading)
            self.assertFalse(HW.read_measurement(db, 1, endpoint, server, "203.0.113.51"))
        with SessionLocal() as db:
            self.assertIsNone(db.get(AppSetting, alias_key))
            self.assertIsNone(db.get(AppSetting, hw_key))
            self.assertEqual(db.scalars(select(ServerAlias)).one().alias, "Legacy alias")
            self.assertEqual(db.scalars(select(HwMeasurement)).one().server_ip, ip)

    def test_stale_catalog_fallback_and_cooldown_on_http_503(self):
        scope = ("ovh-eu", "IE", "eco")
        path = Path(DATA.name) / "ovh-eu_IE_eco.json"
        fetched = time.time() - 7200
        saved = {"v": C.SLIM_VERSION, "fetched": fetched, "plans": {"fixture-v1": {}},
                 "addons": {}, "products": {}, "currency": "EUR"}
        path.write_text(json.dumps(saved))
        os.utime(path, (fetched, fetched))
        response = httpx.Response(503, request=httpx.Request("GET", "https://eu.api.ovh.com/catalog"))
        with (patch.object(C, "CACHE_DIR", DATA.name), patch.dict(C._mem, {}, clear=True),
              patch.object(C.httpx, "get", return_value=response) as fetch):
            self.assertEqual(C.get_catalog(*scope), saved)
            self.assertEqual(C.get_catalog(*scope), saved)
            fetch.assert_called_once()
            with self.assertRaises(httpx.HTTPStatusError):
                C.get_catalog(*scope, refresh=True)

    def test_log_rotation_keeps_all_milestones(self):
        with SessionLocal.begin() as db:
            db.add_all([TaskLog(task_id=1, marker="ORDER_PLACED", msg="confirmed"),
                        TaskLog(task_id=1, marker="ERROR", msg="diagnostic")])
            db.add_all(TaskLog(task_id=1, marker="HEARTBEAT", msg=str(index)) for index in range(3200))
        with patch.dict(W._log_writes, {1: 199}, clear=True):
            W.tlog(1, "HEARTBEAT", "newest")
        with SessionLocal() as db:
            counts = dict(db.execute(select(TaskLog.marker, func.count()).where(TaskLog.task_id == 1)
                                     .group_by(TaskLog.marker)).all())
            self.assertEqual(counts, {"ORDER_PLACED": 1, "ERROR": 1, "HEARTBEAT": 3000})
            self.assertEqual(db.scalar(select(TaskLog.msg).where(TaskLog.task_id == 1)
                                       .order_by(TaskLog.id.desc()).limit(1)), "newest")


    def test_backup_verifier_reads_real_archives_and_detects_corrupt_ciphertext(self):
        from app import cli
        from app.db import engine
        from app.models import Credential, NotifySetting
        from app.security import enc

        with SessionLocal.begin() as db:
            db.add(Credential(user_id=1, endpoint="ovh-eu", app_key_enc=enc("ak"),
                              app_secret_enc=enc("as"), consumer_key_enc=enc("ck")))
            db.add(NotifySetting(user_id=1, telegram_token_enc=enc("fake"), webhook_secret_enc=enc("fake-secret")))
        folder = Path(DATA.name) / "backup"
        folder.mkdir()
        (folder / ".env").write_text("SECRET_KEY=" + os.environ["SECRET_KEY"] + "\n")
        donor = folder / "backup-20261203-120000.db"
        with sqlite3.connect(engine.url.database) as source, sqlite3.connect(donor) as target:
            source.backup(target)
        archive = folder / "fixture.tgz"
        with tarfile.open(archive, "w:gz") as package:
            package.add(donor, arcname=donor.name)
            package.add(folder / ".env", arcname=".env")
        self.assertEqual(cli.main(["verify-backup", str(archive)]), 0)
        self.assertEqual(cli.main(["verify-backup", str(folder)]), 0)
        with sqlite3.connect(donor) as target:
            target.execute("UPDATE notify SET webhook_secret_enc = 'corrupt'")
        self.assertEqual(cli.main(["verify-backup", str(folder)]), 1)
        with tarfile.open(archive, "w:gz") as package:
            package.add(donor, arcname="../escaped.db")
        self.assertEqual(cli.main(["verify-backup", str(archive)]), 1)


if __name__ == "__main__":
    unittest.main()
