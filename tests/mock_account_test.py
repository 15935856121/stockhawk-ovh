"""python tests/mock_account_test.py  - account view (orders + servers) against the fake OVH API, incl. 403."""
import asyncio
import base64
import datetime as dt
import json
import os
import re
import sys
import tempfile
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SECRET_KEY", "x" * 40)
os.environ["DEFAULT_LANG"] = "zh"
TEST_DATA = tempfile.TemporaryDirectory(prefix="stockhawk-account-test-")
os.environ["DATA_DIR"] = TEST_DATA.name
os.makedirs(os.environ["DATA_DIR"], exist_ok=True)

from app import account as A  # noqa: E402
from app import service_details as SD  # noqa: E402
from app import server_backup as SB  # noqa: E402
from app import server_ip as SIP  # noqa: E402
from app import install_storage as IS  # noqa: E402
from app import server_virtual as SV  # noqa: E402
from app import ovh_engine as E  # noqa: E402
from app import ovh_views as V  # noqa: E402
from tests.fake_account import FakeAccountOVH as F  # noqa: E402

E.make_client = lambda *a, **k: F()
CREDS = ("ak", "as", "ck")
ok = True


def check(cond, msg):
    global ok
    print(("PASS " if cond else "FAIL ") + msg)
    ok &= bool(cond)


# rules
paths = {(r["method"], r["path"]) for r in E.ACCESS_RULES}
check(("GET", "/dedicated/server") in paths and ("GET", "/dedicated/server/*") in paths, "access rules include dedicated server GETs")
check("GET=/dedicated/server/*" in E.create_token_url("ovh-eu"), "createToken URL carries the new rules")
check({method for method, path in paths if path.startswith("/ip/")} == {"GET"}, "IP inspection grants read access only")
check(all(r["method"] == "GET" for r in E.ACCESS_RULES if r["path"].startswith("/dedicated")), "server rules are read-only")

# ok
F.mode, F.calls, F.max_inflight, F.delay = "ok", [], 0, 0.02
t0 = time.time()
d = A.fetch_account("ovh-eu", CREDS)
check(d["nichandle"] == "ab12345-ovh" and not d["denied"] and not d["errors"], f"ok: no errors ({d['ms']} ms, {len(F.calls)} GET calls)")
check(d["orders"]["total"] == 9 and d["orders"]["shown"] == 9, "ok: 9 orders")
byid = {r["orderId"]: r for r in d["orders"]["rows"]}
ks = byid[231960777]["summary"]
check(ks["model"] == "KS-LE-3" and ks["dc"] == "bhs" and ks["cpu"] == "Intel Xeon E-2274G" and ks["period"] == "1 个月"
      and ks["ram"].startswith("32GB") and ks["disks"] == ["2×SSD SATA 480GB Soft RAID"] and ks["bandwidth"] == "500 Mbps"
      and ks["domain"] == "ns1234567.ip-203-0-113.net" and len(byid[231960777]["items"]) == 8, f"summary: KS-LE-3 order de-duplicated {ks}")
check(byid[231960100]["summary"]["kindCn"] == "账单" and byid[231950042]["summary"]["kindCn"] == "欠款支付", "summary: invoice / debt labels")
check(byid[231890455]["summary"]["model"] == "Rise-1" and byid[231355790]["summary"]["kind"] == "renew", "summary: rise + renew")
o = next(r for r in d["orders"]["rows"] if r["orderId"] == 231890455)
check(o["orderId"] == 231890455 and o["status"] == "delivered" and o["statusCn"] == "已交付" and o["paid"] and o["amountText"] == "140.20 €", "ok: newest order fields")
check(o["items"][0]["description"].startswith("Rise-1") and o["url"].startswith("https://"), "ok: order items and url")
np_ = next(r for r in d["orders"]["rows"] if r["status"] == "notPaid")
check(not np_["paid"] and np_["payment"] is None and np_["statusCn"] == "未付款", "ok: notPaid order has no payment")
check(not any(c.endswith(f"/{231874012}/payment") for c in F.calls), "ok: payment not requested for notPaid")
s = {x["name"]: x for x in d["servers"]["rows"]}
r1 = s["ns3141592.ip-203-0-113.eu"]
check(r1["state"] == "ok" and r1["stateCn"] == "正常" and r1["dcLabel"] == "法国 GRA" and r1["displayName"] == "rise-paris-01", "ok: server state/dc/name")
check(r1["cpu"] == "Intel Xeon-E 2386G" and r1["cores"] == 6 and r1["threads"] == 12 and r1["ram"] == "32 GB", "ok: cpu/ram")
check(r1["disks"] == ["2×512 GB NVME"] and r1["bandwidthOut"] == r1["bandwidthIn"] == "1 Gbps"
      and r1["renew"] == "自动续费 · 每 1 个月", f"ok: disks/bw/renew {r1['disks']} {r1['bandwidthOut']}")
check(r1["ip"] == "203.0.113.18" and r1["ips"] == ["2001:db8:403:3c76::/64"] and r1["ipCount"] == 2, f"ok: ips (main not repeated as /32) {r1['ips']}")
r2 = s["ns5012345.ip-198-51-100.net"]
check(r2["state"] == "error" and r2["stateCn"] == "故障" and r2["disks"] == ["4×2 TB SATA (raid5)"] and r2["renew"] == "手动续费" and r2["bandwidthOut"] == "250 Mbps", f"ok: second server {r2['disks']}")
check(all(not c.startswith(("/order/cart", "/me/order/") ) or c.startswith("/me/order/") for c in F.calls), "ok: GET only (fake has no POST)")
check(F.max_inflight <= A.WORKERS, f"ok: polite concurrency (max {F.max_inflight} in flight <= {A.WORKERS})")

# denied: servers 403, orders still shown
F.mode, F.calls = "denied", []
d = A.fetch_account("ovh-eu", CREDS)
check(d["denied"] == ["servers"] and d["servers"] is None and d["orders"]["total"] == 9, "denied: servers flagged, orders still loaded")
check("granted" in d["errors"]["servers"], "denied: message kept")

# invalid key
F.mode = "invalid"
d = A.fetch_account("ovh-eu", CREDS)
check(d.get("authInvalid") and d["orders"] is None and d["servers"] is None and not d["denied"], "invalid: authInvalid, not reported as missing rule")

# empty account
F.mode = "empty"
d = A.fetch_account("ovh-eu", CREDS)
check(d["orders"]["total"] == 0 and d["servers"]["total"] == 0 and not d["errors"], "empty: zero orders/servers")


class FakeViews(F):
    mode = "ok"
    mac = "02:00:00:00:00:02"
    root = "/dedicated/server/ns3141592.ip-203-0-113.eu/networkInterfaceController"
    writes = []
    pending_install = False
    pending_reboot = False

    def post(self, path, **kwargs):
        self.writes.append((path, kwargs))
        if path == "/support/tickets/create":
            return {"ticketId": 102}
        if path == "/auth/token":
            return {"token": "fixture-chat+/="}
        if path.endswith("/getConsoleUrl"):
            return "https://console.example.ovhcloud.com/fixture"
        if path.endswith("/features/ipmi/access"):
            return {"taskId": 801, "status": "done"}
        if path.endswith("/reboot"):
            return {"taskId": 802}
        return {"id": 91}

    def put(self, path, **kwargs):
        self.writes.append((path, kwargs))

    def delete(self, path, **kwargs):
        self.writes.append((path, kwargs))
        return {"id": 92}

    def _get(self, path, **kw):
        dedicated = "/dedicated/server/ns3141592.ip-203-0-113.eu"
        if path == dedicated + "/specifications/hardware":
            fixture = super()._get(path, **kw)
            return {**fixture, "defaultDiskGroupId": 1, "diskGroups": [
                {**fixture["diskGroups"][0], "diskGroupId": 1},
                {"diskGroupId": 2, "diskSize": {"value": 4000, "unit": "GB"}, "numberOfDisks": 2, "diskType": "SATA"},
            ]}
        if self.pending_install and path == dedicated + "/task/800":
            return {"function": "reinstallServer", "status": "doing"}
        if self.pending_reboot and path == dedicated + "/task/801":
            return {"function": "hardReboot", "status": "doing"}
        if path == dedicated + "/ips":
            return super()._get(path, **kw) + ["198.51.100.192/28"]
        if path == "/ip/198.51.100.192%2F28":
            return {"type": "failover", "routedTo": {"serviceName": dedicated.rsplit("/", 1)[1]}}
        if path == "/ip/203.0.113.18%2F32":
            return {"type": "dedicated"}
        if path == self.root:
            return [self.mac]
        if path == f"{self.root}/{self.mac}":
            return {"linkType": "public"}
        if path == f"{self.root}/{self.mac}/mrtg":
            assert kw["period"] == "daily"
            return [{"timestamp": 1760000000, "value": {"unit": "bps", "value": 900 if kw["type"].endswith("upload") else 500}},
                    {"timestamp": 1760000001, "value": None}]
        if path == "/me/credit/balance":
            return ["EUR"]
        if path == "/me/credit/balance/EUR":
            return {"balanceName": "EUR", "amount": {"text": "42.00 €"}}
        if path == "/me/bill":
            assert "date.from" in kw
            return ["FR00012"]
        if path == "/me/bill/FR00012":
            return {"billId": "FR00012", "priceWithTax": {"value": 49.98, "text": "49.98 €", "currencyCode": "EUR"},
                    "orderId": 231890455}
        if path == "/me/notification/email/history":
            return [4, 12, 9]
        if path.startswith("/me/notification/email/history/"):
            return {"id": int(path.rsplit("/", 1)[-1]), "subject": "OVH notification",
                    "body": "<html><head><style>ignoreThis</style></head><body><p>Review</p><p>Check account</p></body></html>"}
        if path == "/me/order/231890455/followUp":
            return [{"step": "VALIDATING", "status": "DOING", "history": [
                {"date": "2026-02-01T01:00:00Z", "label": "FRAUD_MANUAL_REVIEW"},
                {"date": "2026-02-01T00:59:00Z", "label": "FRAUD_CHECK"},
            ]}]
        if path == "/me/order/231500118/payment":
            return {"paymentDate": "2026-02-01T01:00:00Z", "paymentType": "debtAccount"}
        return super()._get(path, **kw)


f = FakeViews()
network = V.server_network(f, "ns3141592.ip-203-0-113.eu", "daily")
nic = network["interfaces"][0]
check(nic["up"] == [[1760000000, 900]] and nic["down"] == [[1760000000, 500]], "network: real units, directions and missing samples")
try:
    V.server_network(f, "ns-unowned.example.test", "daily")
except A.ServerNotFound:
    check(not any("ns-unowned" in path for path in FakeViews.calls), "network: never queries an unowned server")
else:
    check(False, "network: rejects unowned server")
check(V.account_overview(f)["credit"]["rows"][0]["amount"] == "42.00 €", "account: credit balance uses amount field")
ov = V.account_overview(f)
check(ov["profile"]["fullName"] == "Alex Martin" and ov["profile"]["organisation"] == "Example Cloud Ltd"
      and ov["default_pm"] and ov["default_pm"]["subType"] == "VISA" and ov["prepaid"][0]["balance"] == "120.50 €",
      "account: enriched profile, default VISA payment method and prepaid balance")
bl = V.billing(f)
check(bl["bills"]["rows"][0]["id"] == "FR00012" and bl["bills"]["sumText"] == "49.98 EUR", "billing: sumText and rows")
vp = V.vps_inventory(f)
check(vp["vps"]["rows"][0]["display"] == "edge-relay-fra" and vp["vps"]["rows"][0]["cores"] == 4
      and vp["vps"]["rows"][0]["renew"] == "自动续费 · 每 1 个月", "vps: model, cores and renewal formatted")
check([row["id"] for row in V.messages(f)["messages"]["rows"]] == [12, 9, 4], "messages: newest first")
check(V.message(f, 12)["body"] == "Review\nCheck account", "messages: HTML content converted to text")
tl = V.order_timeline(f, 231890455)
check(tl["events"][0]["label"] == "FRAUD_MANUAL_REVIEW" and tl["has_fraud"] and tl["amount"] == "140.20 €"
      and tl["summary"]["model"] == "Rise-1" and tl["steps"][0]["latest"] == "2026-02-01T01:00:00Z",
      "orders: official review timeline + order metadata + summary")
check(V.order_timeline(f, 231500118)["payment_date"] == "2026-02-01T01:00:00Z", "orders: cancelled order retains its payment record")
sd = A.fetch_server_detail(f, "ns3141592.ip-203-0-113.eu")
check(sd["current_boot"]["id"] == 1 and len(sd["tasks"]) == 2 and sd["server"]["gateway"] == "203.0.113.254",
      "server detail: active boot, tasks and routing")
from app.i18n import lang_scope
with lang_scope("en"):
    ov_en = V.account_overview(f)
    vp_en = V.vps_inventory(f)
    check(ov_en["default_pm"]["typeCn"] == "Credit card" and ov_en["default_pm"]["statusCn"] == "Valid",
          f"ovh_views pool threads inherit English language: {ov_en['default_pm']}")
    check(vp_en["vps"]["rows"][0]["stateCn"] == "Running" and "Auto-renew" in vp_en["vps"]["rows"][0]["renew"],
          f"vps_inventory pool threads inherit English language: {vp_en['vps']['rows'][0]}")


def test_view_routes():
    from fastapi.testclient import TestClient
    from app.db import auto_migrate, SessionLocal
    from app.hardware_compare import read_measurement
    from app.main import LANG_COOKIE, app, limiter, require_user
    from app.models import User

    auto_migrate()
    with SessionLocal.begin() as db:
        db.add(User(id=2, username="demo", password_hash="fixture"))
    client = TestClient(app, cookies={LANG_COOKIE: "en"})
    check(client.get("/ovh", follow_redirects=False).status_code == 303, "web: OVH account requires login")
    check(client.get("/api/server-directory").status_code == 401, "web: server directory requires login")
    app.dependency_overrides[require_user] = lambda: User(id=2, username="demo", is_admin=False)
    with patch("app.main.account_ctx", return_value=(["ovh-eu"], {})), \
            patch("app.worker.load_creds", return_value=CREDS), patch("app.main.audit"), \
            patch.object(E, "make_client", return_value=FakeViews()):
        for url, marker in (
            ("/ovh", "42.00 €"), ("/ovh?section=billing", "FR00012"), ("/ovh?section=vps", "VPS inventory"),
            ("/ovh?section=messages", "message_id=12"), ("/ovh?section=messages&message_id=12", "Check account"),
            ("/ovh/ovh-eu/orders/231890455", "FRAUD_MANUAL_REVIEW"),
            ("/servers/ovh-eu/ns3141592.ip-203-0-113.eu/network", "900 bps"),
            ("/servers/ovh-eu/ns3141592.ip-203-0-113.eu/inspection", "diskReplacement"),
            ("/servers/ovh-eu/ns3141592.ip-203-0-113.eu/inspection?section=network", "Firewall"),
            ("/vps/ovh-eu/vps-98a1c2d3.vps.ovh.net", "Before upgrade"),
            ("/vps/ovh-eu/vps-98a1c2d3.vps.ovh.net/maintenance", "debian-fixture"),
            ("/vps/ovh-eu/vps-98a1c2d3.vps.ovh.net/maintenance?tab=dns", "relay.example.test"),
            ("/vps/ovh-eu/vps-98a1c2d3.vps.ovh.net/renewal", "P1Y"),
            ("/servers/ovh-eu/ns3141592.ip-203-0-113.eu/renewal", "P1Y"),
            ("/ovh/ovh-eu/support", "Dedicated server delivery update"),
            ("/ovh/ovh-eu/support/101", "The service is being prepared."),
        ):
            page = client.get(url)
            check(page.status_code == 200 and marker in page.text, f"web: {url}")
        directory = client.get("/api/server-directory").json()
        check(len(directory["rows"]) == 2 and all(row["endpoint"] == "ovh-eu" for row in directory["rows"]),
              "web: switcher only lists the selected user's owned dedicated servers")
        check(client.get("/servers/ovh-eu/ns3141592.ip-203-0-113.eu/network?period=invalid").status_code == 400,
              "web: rejects an unsupported traffic range")
        check(client.get("/ovh/ovh-eu/orders/9999").status_code == 404, "web: unknown order gives 404")
        check(client.get("/ovh/ovh-eu/support/9999").status_code == 404, "web: unknown ticket gives 404")
        support_url = "/ovh/ovh-eu/support/101"
        token = re.search(r'name="csrf" value="([^"]+)"', client.get(support_url).text)[1]
        headers = {"Origin": "http://testserver"}
        check(client.post(support_url, data={"action": "reply", "body": "No CSRF"}, headers=headers).status_code == 400,
              "web: ticket reply requires CSRF")
        response = client.post(support_url, data={"action": "reply", "body": "Please check", "csrf": token}, headers=headers,
                               follow_redirects=False)
        check(response.status_code == 303 and FakeViews.writes[-1] == ("/support/tickets/101/reply", {"body": "Please check"}),
              "web: ticket reply uses the account endpoint")
        response = client.post("/vps/ovh-eu/unowned.example.test", data={"action": "reboot", "csrf": token}, headers=headers)
        check(response.status_code == 404 and len(FakeViews.writes) == 1, "web: cannot reboot an unowned VPS")
        response = client.post("/vps/ovh-eu/vps-98a1c2d3.vps.ovh.net", headers=headers, follow_redirects=False,
                               data={"action": "createSnapshot", "description": "Fixture", "csrf": token})
        check(response.status_code == 303 and FakeViews.writes[-1] == ("/vps/vps-98a1c2d3.vps.ovh.net/createSnapshot", {"description": "Fixture"}),
              "web: confirmed VPS snapshot uses the owned service")
        vps = "/vps/ovh-eu/vps-98a1c2d3.vps.ovh.net"
        total = len(FakeViews.writes)
        response = client.post(vps + "/maintenance", headers=headers, data={"action": "restore", "csrf": token, "snapshot_id": "101"})
        check(response.status_code == 400 and len(FakeViews.writes) == total, "web: restoring a snapshot requires service name confirmation")
        response = client.post(vps + "/console", headers=headers, follow_redirects=False, data={"csrf": token})
        check(response.status_code == 303 and response.headers.get("location") == "https://console.example.ovhcloud.com/fixture",
              "web: VPS console redirects to the official session")
        dedicated = "/servers/ovh-eu/ns3141592.ip-203-0-113.eu/console"
        response = client.post(dedicated, headers=headers, follow_redirects=False, data={"csrf": token})
        check(response.status_code == 303 and FakeViews.writes[-1][1] == {"type": "serialOverLanURL", "ttl": 5},
              "web: server console chooses an actually supported web access type")
        response = client.post(vps + "/maintenance", headers=headers, follow_redirects=False,
                               data={"action": "restore", "csrf": token, "snapshot_id": "101", "confirm_name": "vps-98a1c2d3.vps.ovh.net"})
        check(response.status_code == 303 and FakeViews.writes[-1][0].endswith("/snapshot/revert"),
              "web: confirmed VPS restore uses the current snapshot")
        response = client.post(vps + "/renewal", headers=headers, follow_redirects=False,
                               data={"csrf": token, "mode": "manual", "confirm": "yes", "current_mode": "automatic", "current_period": "P1Y"})
        check(response.status_code == 303 and FakeViews.writes[-1] == ("/services/8801", {"renew": {"mode": "manual", "period": "P1Y"}}),
              "web: renewal switch preserves the exact existing period")
        server = "/servers/ovh-eu/ns3141592.ip-203-0-113.eu"
        limiter.hits.pop("ovh_view:2", None)
        detail = client.get(server)
        check(detail.status_code == 200 and all(marker in detail.text for marker in
              ("Power on", "Disk group 2", "Keep the data on other disk groups", "disk_revision",
               "Restart into rescue", "Restart from disk", 'href="#task-801"')),
              "web: server detail shows rescue actions, reboot task, power state and disk groups")
        page = client.get(server + "/inspection")
        check(page.status_code == 200 and "Datacenter maintenance fixture" in page.text and "2 min 5 sec" in page.text,
              "web: maintenance shows ongoing work and elapsed installation time")
        storage_page = client.get(server + "/installation")
        check(storage_page.status_code == 200 and all(marker in storage_page.text for marker in
              ("Advanced partitioning and RAID", "ext4, xfs, swap, zfs", "Hardware RAID supported", "default")),
              "web: advanced install renders the selected template and server-reported disk groups")
        support = client.get("/ovh/ovh-eu/support", params={"server": server.split("/")[-1]})
        check(support.status_code == 200 and 'value="dedicated" selected' in support.text
              and 'name="service_name" maxlength="253" value="ns3141592.ip-203-0-113.eu"' in support.text
              and "OVH live chat" in support.text,
              "web: opening a ticket from a dedicated server prepopulates the selected service")
        check(client.get("/ovh/ovh-eu/support?server=unowned.example.test").status_code == 404,
              "web: support prefilling rejects a server outside the account")
        chat_path = "/ovh/ovh-eu/support/chat"
        before_chat = len(FakeViews.writes)
        response = client.post(chat_path, headers=headers, data={"product": "dedicated"})
        check(response.status_code == 400 and len(FakeViews.writes) == before_chat,
              "web: the official chat session requires CSRF")
        response = client.post(chat_path, headers=headers, data={"product": "unrelated", "csrf": token})
        check(response.status_code == 400 and len(FakeViews.writes) == before_chat,
              "web: the chat session rejects unrelated queues")
        response = client.post(chat_path, headers=headers, follow_redirects=False, data={"product": "dedicated", "csrf": token})
        launch = urlsplit(response.headers.get("location", ""))
        parameters = parse_qs(launch.query)
        check(response.status_code == 303 and launch.hostname == "agent-chat.ovhcloud.com"
              and parameters.get("sysparm_session_id") == ["fixture-chat+/="] and parameters.get("sysparm_region") == ["EU"]
              and parameters.get("sysparm_queue") == ["dedicated"] and len(FakeViews.writes) == before_chat + 1
              and "no-store" in response.headers.get("cache-control", "") and response.headers.get("referrer-policy") == "no-referrer",
              "web: chat launches exactly one session on the official origin with the selected account and product")
        page = client.get(server + "/inspection?section=options")
        check(page.status_code == 200 and all(s in page.text for s in (
            "ftpbackup.example.test", "backup-fixture", "198.51.100.128/28", "Add access rule", "2000 Mbps", "failover")),
            "web: backup inventory and upgrade options show the selected server's provider capabilities")
        page = client.get(server + "/inspection?section=network")
        check(page.status_code == 200 and all(s in page.text for s in (
            "Virtual MAC", "vm-fixture", "pn-fixture-1", "pn-fixture-2", "Join vRack")),
            "web: network settings show the server's addresses, memberships and eligible private networks")
        response = client.post(server + "/inspection/network", headers=headers, follow_redirects=False,
                               data={"action": "vrack-join", "rack": "pn-fixture-2", "csrf": token})
        check(response.status_code == 303 and response.headers.get("location") == server + "/inspection?section=network"
              and FakeViews.writes[-1] == ("/vrack/pn-fixture-2/dedicatedServer", {"dedicatedServer": server.split("/")[-1]}),
              "web: vRack attachment targets the selected service and eligible account network")
        total = len(FakeViews.writes)
        response = client.post(server + "/inspection/backup", headers=headers,
                               data={"action": "delete-storage", "confirm_name": "other", "csrf": token})
        check(response.status_code == 400 and len(FakeViews.writes) == total,
              "web: deleting backup storage requires the exact server name")
        response = client.post(server + "/inspection/backup", headers=headers, follow_redirects=False,
                               data={"action": "add-access", "block": "198.51.100.128/28", "protocol": ["ftp", "nfs"], "csrf": token})
        check(response.status_code == 303 and response.headers.get("location") == server + "/inspection?section=options"
              and FakeViews.writes[-1] == ("/dedicated/server/ns3141592.ip-203-0-113.eu/features/backupFTP/access",
                                          {"ipBlock": "198.51.100.128/28", "ftp": True, "cifs": False, "nfs": True}),
              "web: backup authorization stages exactly the selected protocols and block")
        page = client.get(server + "/inspection?section=ip")
        check(page.status_code == 200 and all(s in page.text for s in (
            "mail.example.test", "sdns.example.test", "Permanent mitigation", "Switch dedicated server")),
            "web: dedicated IP page includes PTR, secondary DNS and IPv4 protection details")
        ip_form = {"action": "reverse-save", "address": "203.0.113.18", "hostname": "New.Example.Test."}
        total = len(FakeViews.writes)
        response = client.post(server + "/inspection/ip", data=ip_form, headers=headers)
        check(response.status_code == 400 and len(FakeViews.writes) == total, "web: DNS writes require CSRF")
        response = client.post(server + "/inspection/ip", data={**ip_form, "csrf": token}, headers=headers,
                               follow_redirects=False)
        check(response.status_code == 303 and response.headers.get("location") == server + "/inspection?section=ip"
              and FakeViews.writes[-1] == ("/ip/203.0.113.18%2F32/reverse",
                                          {"ipReverse": "203.0.113.18", "reverse": "new.example.test"}),
              "web: rDNS uses the provider's exact allocated block and preserves server context")
        page = client.get(server + "/comparison")
        check(page.status_code == 200 and "current service billing record" in page.text and "Switch dedicated server" in page.text,
              "web: dedicated hardware comparison uses the billed options and retains server navigation")
        check("+781%" in page.text and "Record measurements (optional)" in page.text,
              "web: configuration page highlights how much storage changed without requiring a sample")
        directory = client.get("/servers", follow_redirects=False)
        check(directory.status_code == 303 and directory.headers["location"].endswith(server + "/comparison"),
              "web: configuration entry opens the first owned server immediately")
        renewal = client.get(server + "/renewal")
        check(renewal.status_code == 200 and "23.00 EUR" in renewal.text,
              "web: dedicated renewal adds the billed options to the base price")
        alias = client.post(server + "/alias", data={"csrf": token, "alias": "Fixture nickname"}, headers=headers,
                            follow_redirects=False)
        lookup = client.get("/api/server-directory").json()
        check(alias.status_code == 303 and any(row.get("alias") == "Fixture nickname" for row in lookup["rows"]),
              "web: a server-local alias appears in the owned directory")
        check(client.post("/servers/ovh-eu/unowned.example.test/alias", data={"csrf": token, "alias": "other"},
                          headers=headers).status_code == 404, "web: aliases require an owned server")
        payload = {"captured_at": dt.datetime.now(dt.timezone.utc).isoformat(), "addresses": ["203.0.113.19"], "ram_bytes": 64 * 2**30,
                   "cpu": {"model": "Intel Xeon E-2386G", "cores": 6, "threads": 12},
                   "disks": [{"kind": "nvme", "bytes": 512110190592}] * 2}
        client.post(server + "/measurements", data={"csrf": token, "measurement": json.dumps(payload)}, headers=headers, follow_redirects=False)
        with SessionLocal() as db:
            check(not read_measurement(db, 2, "ovh-eu", "ns3141592.ip-203-0-113.eu"), "web: mismatched measurement IP is not saved")
        payload["addresses"] = ["203.0.113.18"]
        response = client.post(server + "/measurements", data={"csrf": token, "measurement": json.dumps(payload), "download_mbps": "9200"},
                               headers=headers, follow_redirects=False)
        check(response.status_code == 303 and response.headers["location"] == server + "/comparison", "web: successful hardware import returns to the same machine")
        page = client.get(server + "/comparison")
        check("Measured upgrade" in page.text and "9200 Mbps" in page.text and "exceeded the recorded bandwidth" in page.text,
              "web: real upgrades and network samples have distinct measured results")
    app.dependency_overrides.pop(require_user)


test_view_routes()

vps_name = "vps-98a1c2d3.vps.ovh.net"
service_fake = FakeViews()
dedicated_name = "ns3141592.ip-203-0-113.eu"
public_key = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(32)).decode()
for bad_request in (
    lambda: SD.request_vps_rebuild(service_fake, vps_name, "foreign-template", ""),
    lambda: SD.request_vps_rebuild(service_fake, vps_name, "debian-fixture", "foreign-key"),
    lambda: SD.request_vps_snapshot_change(service_fake, vps_name, "delete", "100"),
    lambda: SD.change_vps_reverse(service_fake, vps_name, "203.0.113.19", "foreign.example.test"),
    lambda: SD.change_vps_reverse(service_fake, vps_name, "198.51.100.210", "https://invalid.example.test"),
    lambda: SD._console_url("https://ovhcloud.com.not-ovh.example/"),
    lambda: SD.change_renewal(service_fake, vps_name, "vps", "automatic", "P1M", "manual"),
    lambda: SIP.change_ip_settings(service_fake, dedicated_name, "reverse-delete", "198.51.100.77"),
    lambda: SIP.change_ip_settings(service_fake, dedicated_name, "mitigation-on", "2001:db8:403:3c76::1"),
    lambda: SIP.change_ip_settings(service_fake, dedicated_name, "dns-delete", hostname="other.example.test"),
    lambda: SB.change_backup(service_fake, dedicated_name, "ovh-eu", "add-access", "0.0.0.0/0", ("ftp",)),
    lambda: SB.change_backup(service_fake, dedicated_name, "ovh-eu", "add-access", "198.51.100.128/28"),
    lambda: SB.change_backup(service_fake, dedicated_name, "ovh-us", "activate"),
    lambda: SV.change_network(service_fake, dedicated_name, "vrack-join", rack="foreign-vrack"),
    lambda: SV.change_network(service_fake, dedicated_name, "mac-create", address="203.0.113.18", machine="Fixture", kind="ovh"),
    lambda: SV.change_network(service_fake, dedicated_name, "mac-link", address="198.51.100.199", mac="02:00:00:00:00:99", machine="Fixture"),
):
    before = len(service_fake.writes)
    try:
        bad_request()
    except SD.InvalidServiceAction:
        check(len(service_fake.writes) == before, "service guards reject foreign or stale parameters before writing")
    else:
        check(False, "service guards reject foreign or stale parameters before writing")

SD.request_vps_rebuild(service_fake, vps_name, "debian-fixture", "fixture-key")
check(service_fake.writes[-1][1] == {"imageId": "debian-fixture", "sshKey": "fixture-key"}, "rebuild uses the current image API")
SD.change_vps_reverse(service_fake, vps_name, "2001:db8:403:99::1", "Node.Example.Test.")
check(service_fake.writes[-1] == (f"/vps/{vps_name}/ips/2001:db8:403:99::1", {"reverse": "node.example.test"}),
      "reverse DNS normalizes the hostname on an owned IPv6 address")
SIP.change_ip_settings(service_fake, dedicated_name, "reverse-save", "2001:db8:403:3c76::3", "IPv6.Example.Test.")
check(service_fake.writes[-1] == ("/ip/2001:db8:403:3c76::%2F64/reverse",
                                {"ipReverse": "2001:db8:403:3c76::3", "reverse": "ipv6.example.test"}),
      "dedicated PTR supports an IPv6 address inside the allocated prefix")
before = len(service_fake.writes)
SIP.change_ip_settings(service_fake, dedicated_name, "mitigation-on", "203.0.113.18")
check(len(service_fake.writes) == before, "dedicated IP protection skips an already enabled policy")
SIP.change_ip_settings(service_fake, dedicated_name, "mitigation-off", "203.0.113.18")
check(service_fake.writes[-1][0] == "/ip/203.0.113.18%2F32/mitigation/203.0.113.18",
      "dedicated IP protection disables the selected owned IPv4")
SB.change_backup(service_fake, dedicated_name, "ovh-eu", "update-access", "203.0.113.18/32", ("cifs",))
check(service_fake.writes[-1] == (f"/dedicated/server/{dedicated_name}/features/backupFTP/access/203.0.113.18%2F32",
                                {"ftp": False, "cifs": True, "nfs": False}),
      "backup authorization encodes CIDR and updates the current ACL")
SB.change_backup(service_fake, "ns5012345.ip-198-51-100.net", "ovh-eu", "activate")
check(service_fake.writes[-1] == ("/dedicated/server/ns5012345.ip-198-51-100.net/features/backupFTP", {}),
      "FTP activation is requested for an owned server with no existing space")
layout = A.fetch_server_detail(service_fake, dedicated_name)["server"]["install_layout"]
for revision, group, active, expected in (
    ("stale", 2, False, A.InvalidInstallStorage),
    (layout["revision"], 3, False, A.InvalidInstallStorage),
    (layout["revision"], 2, True, A.InstallInProgress),
):
    service_fake.pending_install = active
    before = len(service_fake.writes)
    try:
        A.request_debian_install(service_fake, dedicated_name, "debian12_64", public_key,
                                 disk_group=group, disk_revision=revision, keep_other_groups=True)
    except expected:
        check(len(service_fake.writes) == before, "reinstall rejects stale storage, invalid groups, and active installs")
    else:
        check(False, "reinstall rejects stale storage, invalid groups, and active installs")
service_fake.pending_install = False
A.request_debian_install(service_fake, dedicated_name, "debian12_64", public_key,
                         disk_group=2, disk_revision=layout["revision"], keep_other_groups=True)
check(service_fake.writes[-1][1]["storage"] == [{"diskGroupId": 2, "partitioning": {"schemeName": "default"}},
                                              {"diskGroupId": 1, "erase": False}],
      "reinstall targets the selected disk group and preserves every other group")
A.request_debian_install(service_fake, dedicated_name, "debian12_64", public_key)
check("storage" not in service_fake.writes[-1][1], "reinstall preserves the API default without a disk selection")
custom = {"partitioning": {"disks": 1, "layout": [{"fileSystem": "ext4", "mountPoint": "/", "size": 0, "raidLevel": 0}]},
          "hardwareRaid": [{"raidLevel": 1, "disks": 2}]}
A.request_debian_install(service_fake, dedicated_name, "debian12_64", public_key,
                         disk_group=2, disk_revision=layout["revision"], keep_other_groups=True, storage_json=json.dumps(custom))
target, kept = service_fake.writes[-1][1]["storage"]
check(target["diskGroupId"] == 2 and target["partitioning"] == custom["partitioning"]
      and target["hardwareRaid"][0]["raidLevel"] == 1 and kept == {"diskGroupId": 1, "erase": False},
      "advanced storage sends the chosen arrays and partition layout while retaining other disk groups")
for group, config in ((1, custom), (2, {"erase": True}), (2, {"partitioning": {"layout": [
    {"fileSystem": "ntfs", "mountPoint": "/", "size": 0, "raidLevel": 1},
]}})):
    writes = len(service_fake.writes)
    try:
        A.request_debian_install(service_fake, dedicated_name, "debian12_64", public_key, disk_group=group,
                                 disk_revision=layout["revision"], storage_json=json.dumps(config))
    except IS.InvalidStorage:
        check(len(service_fake.writes) == writes, "advanced install rejects incompatible hardware, templates and erase overrides")
    else:
        check(False, "advanced install rejects incompatible hardware, templates and erase overrides")

root = f"/dedicated/server/{dedicated_name}"
SV.change_network(service_fake, dedicated_name, "mac-create", address="198.51.100.199", machine="Fixture", kind="vmware")
check(service_fake.writes[-1] == (root + "/virtualMac",
                                {"ipAddress": "198.51.100.199", "virtualMachineName": "Fixture", "type": "vmware"}),
      "virtual MAC creation uses one routed Additional IP and the chosen virtualization type")
SV.change_network(service_fake, dedicated_name, "mac-unlink", address="198.51.100.198", mac="02:00:00:00:00:09")
check(service_fake.writes[-1][0] == root + "/virtualMac/02:00:00:00:00:09/virtualAddress/198.51.100.198",
      "unlinking a virtual MAC targets exactly the current owned IPv4 association")
SV.change_network(service_fake, dedicated_name, "vrack-leave", rack="pn-fixture-1")
check(service_fake.writes[-1][0] == root + "/vrack/pn-fixture-1", "leaving vRack is scoped to this server's active membership")
check(A.switch_boot_and_reboot(service_fake, dedicated_name, 1, 2, public_key) == 802
      and service_fake.writes[-2:] == [(root, {"bootId": 2, "rescueSshKey": public_key}), (root + "/reboot", {})],
      "rescue startup saves the verified SSH key before requesting exactly one reboot")
check(A.switch_boot_and_reboot(service_fake, dedicated_name, 1, 2) == 802
      and service_fake.writes[-2] == (root, {"bootId": 2, "rescueMail": "ops@example.org"}),
      "rescue startup uses the verified account contact when no key is entered")
for current, pending, error in ((2, False, A.BootChanged), (1, True, A.RebootInProgress)):
    service_fake.pending_reboot = pending
    before = len(service_fake.writes)
    try:
        A.switch_boot_and_reboot(service_fake, dedicated_name, current, 2, public_key)
    except error:
        check(len(service_fake.writes) == before, "rescue never writes when the confirmation is stale or reboot is active")
    else:
        check(False, "rescue never writes when the confirmation is stale or reboot is active")
service_fake.pending_reboot = False
with patch.object(service_fake, "post", side_effect=TimeoutError) as send_reboot:
    try:
        A.switch_boot_and_reboot(service_fake, dedicated_name, 1, 1)
    except A.BootSavedRebootUnconfirmed:
        check(send_reboot.call_count == 1 and service_fake.writes[-1] == (root, {"bootId": 1}),
              "partial disk reboot is reported with the saved boot mode and no replay")
    else:
        check(False, "partial disk reboot is reported with the saved boot mode and no replay")
with patch.object(service_fake, "get", return_value={"billing": {"renew": {"capacities": {"mode": ["automatic"]},
                  "current": {"mode": "automatic", "period": "P1Y"}}}}) as read:
    read.side_effect = [[vps_name], {"serviceId": 8801, "renew": {"forced": False}}, read.return_value]
    before = len(service_fake.writes)
    try:
        SD.change_renewal(service_fake, vps_name, "vps", "automatic", "P1Y", "manual")
    except SD.InvalidServiceAction:
        check(len(service_fake.writes) == before, "renewal refuses a mode missing from this service's capabilities")
    else:
        check(False, "renewal refuses a mode missing from this service's capabilities")


# cache: immediate return, background fetch, TTL, refresh gap
async def cache_test():
    F.mode, F.delay = "ok", 0.05
    service_calls_before = F.calls.count("/services/8802")
    c = A.AccountCache()
    first = c.get(1, "ovh-eu", CREDS)
    check(first["loading"] and first["data"] is None, "cache: first call returns at once with loading")
    t0 = time.time()
    while c.get(1, "ovh-eu", CREDS)["loading"]:
        await asyncio.sleep(0.05)
    e = c.get(1, "ovh-eu", CREDS)
    check(e["data"]["orders"]["total"] == 9 and not e["loading"], f"cache: data after {time.time() - t0:.2f}s")
    service_calls = F.calls.count("/services/8802")
    check(service_calls == service_calls_before + 1 and any(hit["spec"]["source"] == "billing" for hit in e["billing"].values()),
          "cache: inventory automatically reads account billing data for owned servers")
    n = len(F.calls)
    check(not c.get(1, "ovh-eu", CREDS, refresh=True)["loading"], "cache: refresh within gap is ignored")
    c.s[next(k for k in c.s if k[:2] == (1, "ovh-eu"))]["started"] -= A.MIN_REFRESH_GAP + 1
    check(c.get(1, "ovh-eu", CREDS, refresh=True)["loading"], "cache: manual refresh starts a fetch")
    while c.get(1, "ovh-eu", CREDS)["loading"]:
        await asyncio.sleep(0.05)
    check(len(F.calls) > n, "cache: refresh re-fetched")
    check(F.calls.count("/services/8802") == service_calls, "cache: overview refresh reuses recent account billing specifications")
    c.s[next(k for k in c.s if k[:2] == (1, "ovh-eu"))]["ts"] -= A.CACHE_TTL + 1
    check(c.get(1, "ovh-eu", CREDS)["loading"], "cache: stale after TTL")
    c.drop_user(1)
    check(not c.s, "cache: drop_user clears")
    F.delay = 0

asyncio.run(cache_test())
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
