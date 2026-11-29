"""Fake OVH API for the read-only account view (orders + dedicated servers). mode: ok | denied | invalid | empty."""
import datetime as dt
import threading

import ovh.exceptions as oe


class _Resp:
    def __init__(self, code): self.status_code, self.headers = code, {"X-OVH-QueryID": "EU.fake-1"}


def _iso(days_ago, h=10):
    t = dt.datetime.now(dt.timezone(dt.timedelta(hours=1))) - dt.timedelta(days=days_ago)
    return t.replace(hour=h, minute=12, second=5, microsecond=0).isoformat()


def _day(days):
    return (dt.date.today() + dt.timedelta(days=days)).isoformat()


ORDERS = {
    231890455: dict(days=2, status="delivered", eur=140.20, desc=["Rise-1 | Intel Xeon-E 2386G", "Installation"], pay=("creditCard", 2)),
    231874012: dict(days=6, status="notPaid", eur=57.48, desc=["KS-LE-B | Intel Xeon-D 1521"], pay=None),
    231702334: dict(days=19, status="delivering", eur=96.59, desc=["Advance-1 Gen 2", "Bandwidth 1 Gbps"], pay=("paypal", 19)),
    231500118: dict(days=41, status="cancelled", eur=33.59, desc=["KS-A | Intel i7-6700k"], pay=None),
    231355790: dict(days=73, status="delivered", eur=26.39, desc=["Renouvellement ns31337.ip-203-0-113.eu"], pay=("creditCard", 73)),
    # real OVH style: every item twice (setup + rental), unordered, internal *001.001 cart refs
    231960777: dict(days=1, status="delivering", eur=21.24, desc=[
        ("2x SSD SATA 480GB Soft RAID rental - 1 month", "*001.001"), ("KS-LE-3 rental - datacenter bhs", "*001.001"),
        ("Intel Xeon E-2274G", "*001.001"), ("32GB DDR4 ECC 2666MHz", "*001.001"),
        ("2x SSD SATA 480GB Soft RAID", "*001.001"), ("KS-LE-3 rental - 1 month", "ns1234567.ip-203-0-113.net"),
        ("32GB DDR4 ECC 2666MHz rental - 1 month", "*001.001"), ("Bandwidth 500 Mbps", "*001.001")],
        pay=("creditCard", 1)),
    231960100: dict(days=9, status="delivered", eur=12.30, desc=["Invoice IE1234567"], pay=("creditCard", 9)),
    231950042: dict(days=12, status="delivered", eur=8.61, desc=["debt2016v1.payment.4242"], pay=("creditCard", 12)),
    231912345: dict(days=4, status="checking", eur=64.04, desc=["KS-5 | Intel Xeon-E3 1270 v6"], pay=("debtAccount", 4)),
}
SERVERS = {
    "ns3141592.ip-203-0-113.eu": dict(
        info=dict(name="ns3141592.ip-203-0-113.eu", state="ok", datacenter="gra3", os="debian12_64", ip="203.0.113.18",
                  reverse="ns3141592.ip-203-0-113.eu", commercialRange="rise-1", monitoring=True, rack="G317B07", linkSpeed=1000,
                  iam={"displayName": "rise-paris-01"}),
        si=dict(creation=_day(-2), expiration=_day(28), status="ok", renew={"automatic": True, "period": 1, "deleteAtExpiration": False}),
        hw=dict(processorName="Intel Xeon-E 2386G", numberOfProcessors=1, coresPerProcessor=6, threadsPerProcessor=12,
                defaultDiskGroupId=1,
                memorySize={"unit": "MB", "value": 32768}, description="RISE-1 - Intel Xeon-E 2386G",
                diskGroups=[{"diskGroupId": 1, "diskSize": {"unit": "GB", "value": 512}, "numberOfDisks": 2,
                             "diskType": "NVME", "defaultHardwareRaidType": "N/A"}]),
        net=dict(bandwidth={"OvhToInternet": {"unit": "Mbps", "value": 1000}, "InternetToOvh": {"unit": "Mbps", "value": 1000}, "type": "standard"}),
        ips=["203.0.113.18/32", "2001:db8:403:3c76::/64"]),
    "ns5012345.ip-198-51-100.net": dict(
        info=dict(name="ns5012345.ip-198-51-100.net", state="error", datacenter="bhs6", os="ubuntu2204-server_64", ip="198.51.100.77",
                  reverse="backup.example.org", commercialRange="ks-5", monitoring=False, rack="B106A12", linkSpeed=100),
        si=dict(creation=_day(-340), expiration=_day(9), status="ok", renew={"automatic": False, "manualPayment": True}),
        hw=dict(processorName="Intel Xeon-D 1520", numberOfProcessors=1, coresPerProcessor=4, threadsPerProcessor=8,
                memorySize={"unit": "MB", "value": 16384},
                diskGroups=[{"diskSize": {"unit": "GB", "value": 2000}, "numberOfDisks": 4, "diskType": "SATA", "defaultHardwareRaidType": "raid5"}]),
        net=dict(bandwidth={"OvhToInternet": {"unit": "Mbps", "value": 250}, "InternetToOvh": {"unit": "Mbps", "value": 250}, "type": "standard"}),
        ips=["198.51.100.77/32"]),
}


class FakeAccountOVH:
    mode = "ok"
    calls: list = []
    lock = threading.Lock()
    inflight = 0
    max_inflight = 0
    delay = 0.0

    def __init__(self, *a, **k):
        self._timeout = (5, 20)

    # ---- minimal cart flow so DRY-RUN tasks on the demo server can preview a price (never checks out)
    carts: dict = {}
    _ids = iter(range(500, 10 ** 9))

    def post(self, path, **kw):
        parts = path.strip("/").split("/")
        if path == "/order/cart":
            cid = f"cart{next(self._ids)}"; self.carts[cid] = {"items": {}}
            return {"cartId": cid, "expire": "2099-01-01T00:00:00+00:00"}
        if parts[:2] != ["order", "cart"] or parts[2] not in self.carts:
            raise oe.ResourceNotFoundError(path)
        c = self.carts[parts[2]]
        if parts[3] == "assign":
            return None
        if parts[3] in ("eco", "baremetalServers"):
            iid = next(self._ids); c["items"][iid] = {"planCode": kw.get("planCode"), "cfg": {}}
            return {"itemId": iid}
        if parts[3] == "item" and parts[5] == "configuration":
            c["items"][int(parts[4])]["cfg"][kw["label"]] = kw["value"]; return {}
        if parts[3] == "checkout":
            raise oe.BadParametersError("demo server never checks out")
        raise oe.ResourceNotFoundError(path)

    def delete(self, path, **kw):
        self.carts.pop(path.strip("/").split("/")[2], None)

    def _cart_get(self, parts, path):
        c = self.carts.get(parts[2])
        if c is None:
            raise oe.ResourceNotFoundError(path)
        if len(parts) == 3:
            return {"items": list(c["items"]), "expire": "2099-01-01T00:00:00+00:00"}
        if parts[3] == "checkout":
            return {"prices": {"withTax": {"value": 140.20}, "withoutTax": {"value": 113.98}}}
        if parts[3] == "item":
            iid = int(parts[4]); it = c["items"][iid]
            if len(parts) == 5:
                return {"settings": {"planCode": it["planCode"]}, "prices": [{"label": "TOTAL", "price": {"value": 113.98}}]}
            if len(parts) == 6:
                return list(range(len(it["cfg"])))
            lab = list(it["cfg"])[int(parts[6])]
            return {"label": lab, "value": it["cfg"][lab]}
        raise oe.ResourceNotFoundError(path)

    def get(self, path, **kw):
        import time
        cls = type(self)
        parts = path.split("?")[0].strip("/").split("/")
        if parts[:2] == ["order", "cart"] and len(parts) > 2:
            return self._cart_get(parts, path)
        with cls.lock:
            cls.calls.append(path); cls.inflight += 1; cls.max_inflight = max(cls.max_inflight, cls.inflight)
        try:
            if cls.delay:
                time.sleep(cls.delay)
            return self._get(path, **kw)
        finally:
            with cls.lock:
                cls.inflight -= 1

    def _get(self, path, **kw):
        m = type(self).mode
        p = path.strip("/").split("/")
        if m == "invalid":
            raise oe.InvalidCredential("This credential is not valid", response=_Resp(403))
        if path == "/me":
            return {"nichandle": "ab12345-ovh", "firstname": "Alex", "name": "Martin", "email": "ops@example.org",
                    "organisation": "Example Cloud Ltd", "vat": "IE1234567FA", "country": "IE", "city": "Dublin",
                    "customerCode": "4821-9034-12", "ovhSubsidiary": "IE", "ovhCompany": "ovh",
                    "legalform": "corporation", "state": "complete", "kycValidated": True,
                    "currency": {"code": "EUR", "symbol": "€"}}
        if path == "/dedicated/installationTemplate/debian12_64":
            return {"filesystems": ["ext4", "xfs", "swap", "zfs"], "lvmReady": True, "rootMountpoint": "/"}
        if path == "/dedicated/installationTemplate/debian12_64/partitionScheme":
            return ["default"]
        if path == "/vrack":
            return ["pn-fixture-1", "pn-fixture-2"]
        if path == "/vrack/pn-fixture-2/allowedServices":
            return {"dedicatedServer": ["ns3141592.ip-203-0-113.eu"]}
        if path == "/me/debtAccount":
            return {"dueAmount": {"value": 0.0, "text": "0.00 €", "currencyCode": "EUR"},
                    "pendingAmount": {"value": 0.0, "text": "0.00 €", "currencyCode": "EUR"},
                    "todoAmount": {"value": 0.0, "text": "0.00 €", "currencyCode": "EUR"},
                    "unmaturedAmount": {"value": 0.0, "text": "0.00 €", "currencyCode": "EUR"}}
        if path == "/me/payment/method":
            return [] if m == "empty" else [701, 702]
        if path == "/me/payment/method/701":
            return {"paymentMethodId": 701, "paymentType": "creditCard", "paymentSubType": "VISA",
                    "label": "4970 •••• •••• 4218", "status": "VALID", "default": True,
                    "expirationDate": _day(620), "creationDate": _day(-400)}
        if path == "/me/payment/method/702":
            return {"paymentMethodId": 702, "paymentType": "paypal", "paymentSubType": "",
                    "label": "billing@example.org", "status": "VALID", "default": False,
                    "creationDate": _day(-180)}
        if path == "/me/credit/balance":
            return [] if m == "empty" else ["VOUCHER-EU"]
        if path == "/me/credit/balance/VOUCHER-EU":
            return {"balanceName": "VOUCHER-EU", "type": "VOUCHER",
                    "amount": {"value": 35.0, "text": "35.00 €", "currencyCode": "EUR"},
                    "lastUpdate": _iso(5),
                    "expiringSummary": [{"amount": {"value": 35.0, "text": "35.00 €"}, "expirationDate": _day(45)}]}
        if path == "/me/ovhAccount":
            return [] if m == "empty" else ["ovh-eu-main"]
        if path == "/me/ovhAccount/ovh-eu-main":
            return {"ovhAccountId": "ovh-eu-main",
                    "balance": {"value": 120.50, "text": "120.50 €", "currencyCode": "EUR"},
                    "lastUpdate": _iso(3), "canBeCredited": True}
        if path == "/me/bill":
            return [] if m == "empty" else ["IE902104", "IE894011"]
        if path == "/me/bill/IE902104":
            return {"billId": "IE902104", "orderId": 231890455, "date": _iso(2),
                    "priceWithoutTax": {"value": 113.98, "text": "113.98 €", "currencyCode": "EUR"},
                    "tax": {"value": 26.22, "text": "26.22 €", "currencyCode": "EUR"},
                    "priceWithTax": {"value": 140.20, "text": "140.20 €", "currencyCode": "EUR"},
                    "pdfUrl": "https://www.ovh.com/cgi-bin/order/facture.pdf?reference=IE902104",
                    "url": "https://www.ovh.com/cgi-bin/order/facture.cgi?reference=IE902104"}
        if path == "/me/bill/IE894011":
            return {"billId": "IE894011", "orderId": 231702334, "date": _iso(19),
                    "priceWithoutTax": {"value": 78.53, "text": "78.53 €", "currencyCode": "EUR"},
                    "tax": {"value": 18.06, "text": "18.06 €", "currencyCode": "EUR"},
                    "priceWithTax": {"value": 96.59, "text": "96.59 €", "currencyCode": "EUR"},
                    "pdfUrl": "https://www.ovh.com/cgi-bin/order/facture.pdf?reference=IE894011"}
        if path == "/me/refund":
            return []
        if path == "/me/notification/email/history":
            return [] if m == "empty" else [501, 502, 503]
        if path == "/me/notification/email/history/501":
            return {"id": 501, "date": _iso(2, 12), "subject": "[OVHcloud] Dedicated server ns3141592.ip-203-0-113.eu delivered",
                    "body": "Hello,\n\nYour dedicated server ns3141592.ip-203-0-113.eu (RISE-1) in Gravelines (GRA3) is now ready.\nIPv4: 203.0.113.18\n"}
        if path == "/me/notification/email/history/502":
            return {"id": 502, "date": _iso(2, 11), "subject": "[OVHcloud] Invoice IE902104 available for order #231890455",
                    "body": "Your invoice IE902104 (140.20 EUR incl. VAT) is available in your OVHcloud Control Panel."}
        if path == "/me/notification/email/history/503":
            return {"id": 503, "date": _iso(6, 9), "subject": "[OVHcloud] Order #231874012 awaiting payment / fraud review",
                    "body": "Order #231874012 is awaiting payment confirmation."}
        if path == "/me/sshKey":
            return ["fixture-key"]
        if path in ("/services/8801", "/services/8802"):
            return {"resource": {"product": {"description": "Intel Xeon E-2386G"}},
                    "billing": {"plan": {"invoiceName": "RISE-1", "code": "24rise01-v2"},
                                "pricing": {"duration": "P1M", "interval": 1,
                                            "price": {"value": 20, "currencyCode": "EUR"}},
                                "renew": {"current": {"mode": "automatic", "period": "P1Y"},
                                         "capacities": {"mode": ["automatic", "manual"]}},
                                "lifecycle": {"current": {"pendingActions": []}}}}
        if path == "/services/8802/options":
            return [{"billing": {"plan": {"code": "ram-32g-ddr4-2400"},
                                 "pricing": {"duration": "P1M", "interval": 1,
                                             "price": {"value": 3, "currencyCode": "EUR"}}}},
                    {"billing": {"plan": {"code": "softraid-2x512nvme"},
                                 "pricing": {"duration": "P1M", "interval": 1,
                                             "price": {"value": 0, "currencyCode": "EUR"}}}}]
        if path == "/support/tickets":
            return [] if m == "empty" else [101]
        if path == "/support/tickets/101":
            return {"ticketId": 101, "ticketNumber": 1051, "state": "open", "canBeClosed": True,
                    "subject": "Dedicated server delivery update", "updateDate": _iso(2)}
        if path == "/support/tickets/101/messages":
            return [{"creationDate": _iso(2), "from": "support", "body": "The service is being prepared."}]
        if p[0] == "vps":
            if m == "empty":
                return []
            if len(p) == 1:
                return ["vps-98a1c2d3.vps.ovh.net"]
            if p[1] == "vps-98a1c2d3.vps.ovh.net":
                vrest = "/".join(p[2:])
                if vrest == "":
                    return {"name": "vps-98a1c2d3.vps.ovh.net", "displayName": "edge-relay-fra", "state": "running",
                            "zone": "eu-central-fra", "cluster": "cluster-fra-02", "netbootMode": "local",
                            "model": {"name": "vps-le-4-8-160", "offer": "VPS Value", "version": "2025v1",
                                      "vcore": 4, "memory": 8192, "disk": 160}}
                if vrest == "serviceInfos":
                    return {"creation": _day(-60), "expiration": _day(12), "status": "ok", "serviceId": 8801,
                            "renew": {"automatic": True, "period": 1, "deleteAtExpiration": False}}
                if vrest == "ips":
                    return ["198.51.100.210", "2001:db8:403:99::1"]
                if vrest in ("images/current", "images/available/debian-fixture"):
                    return {"id": "debian-fixture", "name": "Debian 12"}
                if vrest == "images/available":
                    return ["debian-fixture"]
                if vrest in ("ips/198.51.100.210", "ips/2001:db8:403:99::1"):
                    return {"reverse": "relay.example.test"}
                if vrest == "automatedBackup":
                    return {"state": "enabled", "schedule": "02:00", "rotation": 7}
                if vrest == "snapshot":
                    return {"id": 101, "description": "Before upgrade", "creationDate": _iso(2)}
            self._404(path)
        if p[0] == "dedicated":
            if m == "denied":
                raise oe.NotGrantedCall("This call has not been granted", response=_Resp(403))
            if m == "empty" and len(p) == 2:
                return []
            if len(p) == 2:
                return list(SERVERS)
            s = SERVERS.get(p[2]) or self._404(path)
            rest = "/".join(p[3:])
            if rest == "serviceInfos" and p[2] == "ns3141592.ip-203-0-113.eu":
                return {**s["si"], "serviceId": 8802}
            if rest == "boot":
                return [1, 2]
            if rest == "boot/1":
                return {"bootType": "harddisk", "description": "Boot from local NVMe / SATA disk", "kernel": "hd"}
            if rest == "boot/2":
                return {"bootType": "rescue", "description": "OVH rescue-customer (Debian 12 x86_64)", "kernel": "rescue64-pro"}
            if rest == "install/compatibleTemplates":
                return {"ovh": ["debian12_64", "debian13_64"]}
            if rest == "install/status":
                return {"elapsedTime": 125, "progress": [{"comment": "Installing Debian", "status": "done"}]}
            if rest == "install/hardwareRaidProfile":
                return {"controllers": [{"model": "fixture", "disks": [{"diskGroupId": 2, "names": ["c0:d0", "c0:d1"]}]}]}
            if rest == "ongoing":
                return [{"description": "Datacenter maintenance fixture", "todoDate": _iso(0)}]
            if rest == "intervention":
                return [101]
            if rest == "intervention/101":
                return {"type": "diskReplacement", "date": _iso(5)}
            if rest == "features/firewall":
                return {"enabled": False, "mode": "manual", "model": "example"}
            if rest == "vrack":
                return ["pn-fixture-1"]
            if rest == "virtualMac":
                return ["02:00:00:00:00:09"]
            if rest == "virtualMac/02:00:00:00:00:09":
                return {"macAddress": "02:00:00:00:00:09", "type": "ovh"}
            if rest == "virtualMac/02:00:00:00:00:09/virtualAddress":
                return ["198.51.100.198"]
            if rest == "virtualMac/02:00:00:00:00:09/virtualAddress/198.51.100.198":
                return {"ipAddress": "198.51.100.198", "virtualMachineName": "vm-fixture"}
            if rest == "features/backupFTP" and s["info"]["ip"] == "203.0.113.18":
                return {"ftpBackupName": "ftpbackup.example.test", "type": "included",
                        "quota": {"value": 500, "unit": "GB"}, "usage": {"value": 13, "unit": "GB"}}
            if rest == "features/backupFTP/access":
                return ["203.0.113.18/32"]
            if rest == "features/backupFTP/access/203.0.113.18%2F32":
                return {"ftp": True, "nfs": False, "cifs": False, "isApplied": True}
            if rest == "features/backupFTP/authorizableBlocks":
                return ["203.0.113.18/32", "198.51.100.128/28"]
            if rest == "features/backupCloud":
                return {"status": {"code": "ok"}, "storage": {"name": "backup-fixture", "region": "GRA"}}
            if rest == "orderable/bandwidth":
                return {"orderable": True, "premium": ["1000", "2000"]}
            if rest == "orderable/traffic":
                return {"orderable": True, "traffic": ["100Mbps-Unlimited"]}
            if rest == "orderable/backupStorage":
                return {"orderable": True, "capacities": ["500", "1000"]}
            if rest == "orderable/ip":
                return {"ipv4": [{"type": "failover", "ipNumber": 16, "included": False, "blockSizes": ["1", "4"]}]}
            if rest == "features/ipmi":
                return {"supportedFeatures": {"kvmipHtml5URL": False, "serialOverLanURL": True}}
            if rest == "features/ipmi/access":
                assert kw["type"] == "serialOverLanURL"
                return {"value": "https://console.example.ovhcloud.com/fixture"}
            if rest == "task":
                return {"reinstallServer": [800], "hardReboot": [801]}.get(kw.get("function"), [801, 800])
            if rest == "task/801":
                return {"function": "hardReboot", "status": "done", "comment": "Reboot completed cleanly",
                        "startDate": _iso(1, 8), "doneDate": _iso(1, 8)}
            if rest == "task/800":
                return {"function": "reinstallServer", "status": "done", "comment": "Debian 12 (Bookworm) installed",
                        "startDate": _iso(2, 12), "doneDate": _iso(2, 13)}
            if rest == "networkInterfaceController":
                return ["00:25:90:ab:cd:01", "00:25:90:ab:cd:02"]
            if rest == "networkInterfaceController/00:25:90:ab:cd:01":
                return {"linkType": "public", "virtualNetworkInterface": "vni-pub-gra3"}
            if rest == "networkInterfaceController/00:25:90:ab:cd:02":
                return {"linkType": "private", "virtualNetworkInterface": "vni-vrack-01"}
            if rest == "networkInterfaceController/00:25:90:ab:cd:01/mrtg":
                import math
                now_ts = int(dt.datetime.now(dt.timezone.utc).timestamp())
                is_up = str(kw.get("type", "")).endswith("upload")
                pts = []
                for idx in range(36):
                    t_pt = now_ts - (35 - idx) * 2400
                    wave = math.sin(idx * 0.35 + (0.8 if is_up else 0.0)) * 0.4 + 0.6
                    spike = 2.1 if idx in (14, 27) else 1.0
                    base_bps = 185_000_000 if is_up else 420_000_000
                    pts.append({"timestamp": t_pt, "value": {"unit": "bps", "value": round(base_bps * wave * spike)}})
                return pts
            if rest == "secondaryDnsDomains":
                return ["example.test"]
            if rest == "secondaryDnsDomains/example.test":
                return {"dns": "sdns.example.test", "ipMaster": s["info"]["ip"], "creationDate": _iso(2)}
            return {"": {**s["info"], "bootId": 1, "serverId": 314159, "region": "eu-west-gra", "supportLevel": "pro",
                         "powerState": "poweron"},
                    "serviceInfos": s["si"], "specifications/hardware": {**s["hw"], "bootMode": "uefi", "processorArchitecture": "x86_64"},
                    "specifications/network": {**s["net"], "vmac": {"supported": True},
                                               "routing": {"ipv4": {"gateway": "203.0.113.254"}}},
                    "ips": s["ips"]}.get(rest) or self._404(path)
        if p and p[0] == "ip":
            if path == "/ip/203.0.113.18%2F32/reverse":
                return ["203.0.113.18"]
            if path == "/ip/203.0.113.18%2F32/reverse/203.0.113.18":
                return {"reverse": "mail.example.test"}
            if path == "/ip/203.0.113.18%2F32/mitigation":
                return ["203.0.113.18"]
            if path == "/ip/203.0.113.18%2F32/mitigation/203.0.113.18":
                return {"state": "active", "auto": False, "permanent": True}
            if path == "/ip/2001:db8:403:3c76::%2F64/reverse":
                return []
        if p[:2] == ["me", "order"]:
            if len(p) == 2:
                assert "date.from" in kw
                return [] if m == "empty" else sorted(ORDERS)
            oid = int(p[2]); o = ORDERS.get(oid) or self._404(path)
            rest = "/".join(p[3:])
            if rest == "":
                return {"orderId": oid, "date": _iso(o["days"]), "expirationDate": _iso(o["days"] - 14),
                        "priceWithTax": {"value": o["eur"], "text": f"{o['eur']:.2f} €", "currencyCode": "EUR"},
                        "priceWithoutTax": {"value": round(o["eur"] / 1.23, 2), "text": f"{o['eur'] / 1.23:.2f} €"},
                        "url": f"https://www.ovh.com/cgi-bin/order/displayOrder.cgi?orderId={oid}&orderPassword=XXXX"}
            if rest == "status":
                return o["status"]
            if rest == "paymentMethods":
                return {"registered": [701], "paymentMethods": [
                    {"paymentMethodId": 701, "paymentType": "CREDIT_CARD", "status": "VALID", "label": "VISA fixture"},
                ]}
            if rest == "details":
                return [oid * 10 + i for i in range(len(o["desc"]))]
            if p[3] == "details" and len(p) == 5:
                i = int(p[4]) - oid * 10
                d = o["desc"][i]
                desc, dom = d if isinstance(d, tuple) else (d, "*")
                return {"description": desc, "domain": dom, "quantity": 1,
                        "totalPrice": {"text": f"{o['eur'] / len(o['desc']) / 1.23:.2f} €"}}
            if rest == "payment":
                if not o["pay"]:
                    self._404(path)
                return {"paymentType": o["pay"][0], "paymentDate": _iso(o["pay"][1], 11)}
            if rest == "followUp":
                st = o["status"]
                return [
                    {"step": "AVAILABLE", "status": "DONE", "history": [{"date": _iso(o["days"], 10), "label": "ORDER_ACCEPTED", "description": "Order created"}]},
                    {"step": "VALIDATED", "status": "DONE" if o["pay"] else "DOING", "history": [
                        {"date": _iso(o["days"], 11), "label": "PAYMENT_CONFIRMED" if o["pay"] else "FRAUD_MANUAL_REVIEW", "description": "Validated"}]},
                    {"step": "DELIVERING", "status": "DONE" if st == "delivered" else ("DOING" if st == "delivering" else "TODO"), "history": []},
                    {"step": "DELIVERED", "status": "DONE" if st == "delivered" else "TODO", "history": []},
                ]
        self._404(path)

    def _404(self, path):
        raise oe.ResourceNotFoundError(f"Got an invalid (or empty) URL: {path}")
