"""Ordered options and direct measurements must not produce false upgrade claims."""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SECRET_KEY", "fixture-only-" + "x" * 40)
DATA = tempfile.TemporaryDirectory(prefix="stockhawk-hardware-test-")
os.environ["DATA_DIR"] = DATA.name

from app import hardware_compare as H
from app.db import SessionLocal, auto_migrate
from app.models import User


def option(code):
    return {"billing": {"plan": {"code": code}}}


def disk(count, gb, rank):
    return {"n": count, "gb": gb, "rank": rank}


class HardwareCompareTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        auto_migrate()
        with SessionLocal.begin() as db:
            db.add(User(id=1, username="fixture", password_hash="fixture"))

    def test_billing_uses_ordered_options_and_handles_ambiguity(self):
        main = {"resource": {"product": {"description": "Intel Xeon E-2386G"}}}
        options = [option("bandwidth-500-ks"), option("ram-32g-ddr4-2400"), option("hybridsoftraid-2x4000sa-2x450nvme-v1")]
        result = H.parse_purchased_spec(main, options)
        self.assertEqual(result["ramGb"], 32)
        self.assertEqual(result["disks"], [disk(2, 450, 3), disk(2, 4000, 0)])
        self.assertEqual(result["cpu"]["model"], "Intel Xeon E-2386G")
        unknown = H.parse_purchased_spec(main, options + [option("ram-64g-ddr4"), option("softraid-2x512nvme-v2")])
        self.assertIsNone(unknown["ramGb"])
        self.assertEqual(unknown["disks"], [])

    def test_storage_capacity_does_not_hide_loss_of_nvme(self):
        purchased = {"disks": [disk(2, 450, 3), disk(2, 4000, 0)]}
        changed = {"disks": [disk(2, 512, 2), disk(4, 4000, 0)]}
        self.assertEqual(H.compare(purchased, changed, True)[0], "different")
        improved = {"disks": [disk(2, 512, 3), disk(2, 4000, 0)]}
        self.assertEqual(H.compare(purchased, improved, True)[0], "upgrade")
        self.assertEqual(H.compare(purchased, improved)[0], "reported_upgrade")
        measured_same = {"disks": [disk(2, 450.098, 3), disk(2, 4000.787, 0)]}
        self.assertEqual(H.compare(purchased, measured_same, True)[1]["disk"], "same")

    def test_inventory_can_compare_a_server_without_a_local_order(self):
        row = {"name": "imported.fixture", "ip": "203.0.113.18", "serviceId": 8802,
               "hardware": {"ramGb": 64, "disks": [disk(2, 512, 3)]}}
        billed = {"ramGb": 32, "disks": [disk(2, 512, 2)]}
        seen = {("imported.fixture", 8802, "203.0.113.18"): {"spec": billed}}
        with SessionLocal() as db:
            report = H.comparison_summaries(db, 1, "ovh-eu", [row], seen).get(row["name"])
            self.assertEqual(report["result"], "reported_upgrade")
            self.assertEqual(len(report["upgrades"]), 2)
            self.assertEqual(H.comparison_summaries(db, 1, "ovh-eu", [{**row, "ip": "203.0.113.19"}], seen), {})
        self.assertEqual(H.field_gain(billed, row["hardware"], "ram", "upgrade"), "+100%")
        self.assertEqual(H.field_gain(billed, row["hardware"], "disk", "upgrade"), H.T("介质升级"))

    def test_cpu_model_change_is_not_inferred_to_be_faster(self):
        purchased = {"cpu": {"model": "Intel Xeon E3-1245 v5", "cores": 4}}
        actual = {"cpu": {"model": "Intel(R) Xeon(R) CPU E3-1245 v6 @ 3.70GHz", "cores": 4}}
        self.assertEqual(H.compare(purchased, actual, True)[0], "different")
        actual["cpu"]["model"] = "Intel(R) Xeon(R) CPU E3-1245 v5 @ 3.50GHz"
        self.assertEqual(H.compare(purchased, actual, True)[1]["cpu"], "same")
        self.assertEqual(H.compare(purchased, actual, True)[0], "partial")

    def test_samples_require_the_selected_host_and_preserve_newer_evidence(self):
        now = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)
        ip = "203.0.113.18"
        data = {"captured_at": now.isoformat(), "addresses": [ip], "ram_bytes": 64 * 2**30,
                "disks": [{"kind": "nvme", "bytes": 512110190592}] * 2}
        with self.assertRaises(H.BadMeasurement):
            H.measurement_from_text(json.dumps(data), "203.0.113.19")
        measured = H.measurement_from_text(json.dumps(data), ip, {"upload_mbps": "480", "download_mbps": "9350"})
        self.assertEqual(measured["hardware"]["disks"], [disk(2, 512.11, 3)])
        self.assertEqual([row["above"] for row in H.network_rows({"bandwidthOut": "500 Mbps", "bandwidthIn": "1 Gbps"}, measured)],
                         [False, True])
        with SessionLocal() as db:
            H.save_measurement(db, 1, "ovh-eu", "server.fixture", measured, {"ramGb": 32})
            with self.assertRaises(H.BadMeasurement):
                H.save_measurement(db, 1, "ovh-eu", "server.fixture", {**measured, "captured_at": "2025-01-01T00:00:00+00:00"}, {})
            self.assertEqual(H.read_measurement(db, 1, "ovh-eu", "server.fixture", ip)["result"], "upgrade")
            self.assertEqual(H.read_measurement(db, 2, "ovh-eu", "server.fixture", ip), {})
            self.assertEqual(H.read_measurement(db, 1, "ovh-eu", "server.fixture", "203.0.113.19"), {})


if __name__ == "__main__":
    unittest.main()
