"""On-demand inventory, billing and diagnostics for the authenticated OVH account."""
from __future__ import annotations

import datetime as dt
import math
import re
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import quote

from ovh.exceptions import ResourceNotFoundError

from . import account as A
PERIODS = {"hourly": "小时", "daily": "天", "weekly": "周", "monthly": "月", "yearly": "年"}


def _read(c, path, **params):
    try:
        return A._get(c, path, **params), ""
    except A.Denied:
        return None, "denied"
    except ResourceNotFoundError:
        return None, "unavailable"
    except Exception:
        return None, "error"


def _collection(c, path, limit, fields, newest=False, **params):
    ids, error = _read(c, path, **params)
    if error:
        return {"rows": [], "total": 0, "failed": 0, "error": error}

    def detail(key):
        record, failure = _read(c, f"{path}/{quote(str(key), safe='')}")
        return fields(record) if not failure and isinstance(record, dict) else None

    keys = list(ids or [])
    if newest:
        def sequence(key):
            number = re.search(r"\d+$", str(key))
            return int(number[0]) if number else 0

        keys.sort(key=sequence, reverse=True)
    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        details = list(pool.map(detail, keys[:limit]))
    return {"rows": [item for item in details if item is not None], "total": len(ids or []),
            "failed": details.count(None), "error": ""}


def account_overview(c):
    me, me_error = _read(c, "/me")
    debt, debt_error = _read(c, "/me/debtAccount")
    methods = _collection(c, "/me/payment/method", 12, lambda row: {
        "type": row.get("paymentType"), "status": row.get("status"), "default": row.get("default"),
    })
    credit = _collection(c, "/me/credit/balance", 12, lambda row: {
        "name": row.get("balanceName"), "amount": A._price(row.get("amount"))[1],
    })
    me, debt = me or {}, debt or {}
    return {"profile": {key: me.get(key) for key in ("nichandle", "state", "ovhSubsidiary", "kycValidated")},
            "me_error": me_error, "debt_error": debt_error, "due": A._price(debt.get("dueAmount"))[1],
            "pending": A._price(debt.get("pendingAmount"))[1], "methods": methods, "credit": credit}


def billing(c):
    since = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=A.ORDER_DAYS)).isoformat()

    def bill_fields(row):
        return {"id": row.get("refundId") or row.get("billId"), "order": row.get("orderId"),
                "original": row.get("originalBillId"), "date": row.get("date"),
                "total": A._price(row.get("priceWithTax"))[1]}

    bills = _collection(c, "/me/bill", 20, bill_fields, newest=True, **{"date.from": since})
    refunds = _collection(c, "/me/refund", 20, bill_fields, newest=True, **{"date.from": since})
    for section in (bills, refunds):
        section["rows"].sort(key=lambda row: row["date"] or "", reverse=True)
    return {"bills": bills, "refunds": refunds, "days": A.ORDER_DAYS}


def messages(c):
    return {"messages": _collection(c, "/me/notification/email/history", 15, lambda row: {
        "id": row.get("id"), "date": row.get("date"), "subject": row.get("subject"),
    }, newest=True)}


class _MessageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.ignored = set()

    def handle_starttag(self, tag, attrs):
        if tag in {"head", "script", "style"}:
            self.ignored.add(tag)
        if not self.ignored and tag in {"br", "p", "div", "tr", "li"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        self.ignored.discard(tag)

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)


def message(c, message_id):
    value, error = _read(c, f"/me/notification/email/history/{message_id}")
    row = value or {}
    body = (row.get("body") or "")[:80000]
    if re.search(r"<(?:!doctype\b|html\b|body\b|table\b|br\b|p\b)", body, re.I):
        text = _MessageText()
        text.feed(body)
        text.close()
        body = "\n".join(line.strip() for line in "".join(text.parts).splitlines() if line.strip())
    return {"subject": row.get("subject"), "date": row.get("date"), "body": body, "error": error}


def vps_inventory(c):
    names, error = _read(c, "/vps")
    if error:
        return {"vps": {"rows": [], "total": 0, "failed": 0, "error": error}}

    def detail(name):
        path = "/vps/" + quote(name, safe="")
        info, failure = _read(c, path)
        if failure:
            return {"name": name, "error": failure}
        info = info or {}
        service = A._soft(c, path + "/serviceInfos", {}) or {}
        model = info.get("model") or {}
        ips = A._soft(c, path + "/ips", []) or []
        return {"name": name, "display": info.get("displayName"), "state": info.get("state"),
                "zone": info.get("zone") or info.get("cluster"), "model": model.get("name"),
                "cores": model.get("vcore") or info.get("vcore"),
                "ram": A._fmt_gb(A._size({"value": model.get("memory") or info.get("memoryLimit"), "unit": "MB"})),
                "disk": A._fmt_gb(model.get("disk")), "ips": ips[:8], "expiration": service.get("expiration")}

    names = sorted(names or [])
    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        rows = list(pool.map(detail, names[:A.SERVER_LIMIT]))
    return {"vps": {"rows": rows, "total": len(names), "failed": sum(bool(row.get("error")) for row in rows), "error": ""}}


def order_timeline(c, order_id):
    path = f"/me/order/{order_id}"
    status, error = _read(c, path + "/status")
    if error:
        return {"error": error}
    steps, follow_error = _read(c, path + "/followUp")
    events = [event for step in (steps or []) for event in (step.get("history") or []) if event.get("date")]
    events.sort(key=lambda row: row["date"], reverse=True)
    payment = A._soft(c, path + "/payment", {}) or {}
    return {"status": A.ORDER_STATUS_CN.get(status, status), "events": events, "follow_error": follow_error,
            "payment_date": payment.get("paymentDate"), "payment_type": A.PAY_CN.get(payment.get("paymentType"), payment.get("paymentType"))}


def _points(data):
    points = []
    for row in data or []:
        ts = row.get("timestamp")
        sample = row.get("value") or {}
        rate = sample.get("value")
        if (isinstance(ts, (int, float)) and isinstance(rate, (int, float)) and math.isfinite(ts)
                and math.isfinite(rate) and rate >= 0 and sample.get("unit") == "bps"):
            points.append([ts, rate])
    return sorted(points)


def server_network(c, name, period):
    path = A._owned_server_path(c, name) + "/networkInterfaceController"
    macs, error = _read(c, path)

    def interface(mac):
        nic, failure = _read(c, f"{path}/{mac}")
        kind = (nic or {}).get("linkType") or ""
        row = {"mac": mac, "kind": kind, "up": [], "down": [], "errors": [failure] if failure else []}
        if kind != "private":
            for key, direction in (("up", "upload"), ("down", "download")):
                data, partial = _read(c, f"{path}/{mac}/mrtg", period=period, type=f"traffic:{direction}")
                row[key] = _points(data)
                if partial and partial not in row["errors"]:
                    row["errors"].append(partial)
        return row

    valid_macs = [mac for mac in (macs or []) if re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", mac)]
    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        rows = list(pool.map(interface, valid_macs[:12]))
    return {"interfaces": rows, "error": error}
