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
from . import fx as FX
from . import ordersum as OS
from . import ovh_engine as E
from .i18n import T, TDict, get_lang, lang_scope

PERIODS = TDict({"hourly": "小时", "daily": "天", "weekly": "周", "monthly": "月", "yearly": "年"})
ACCOUNT_STATE_CN = TDict({"complete": "正常", "incomplete": "待完善"})
LEGAL_CN = TDict({"individual": "个人", "corporation": "企业", "association": "机构",
                  "administration": "公共机构", "personalcorporation": "个体工商户", "other": "其他"})
PM_STATUS_CN = TDict({"VALID": "有效", "EXPIRED": "已过期", "CANCELED": "已取消", "CANCELLED": "已取消",
                      "CREATED": "待验证", "ERROR": "异常", "PAUSED": "已暂停", "TOO_MANY_FAILURES": "失败过多"})
VPS_STATE_CN = TDict({"running": "运行中", "stopped": "已关机", "stopping": "关机中", "rebooting": "重启中",
                      "installing": "安装中", "maintenance": "维护中", "rescued": "救援模式",
                      "backuping": "备份中", "upgrading": "升级中"})
FOLLOW_STEP_CN = TDict({"VALIDATING": "付款与审核", "VALIDATED": "订单确认", "DELIVERING": "部署交付中",
                        "AVAILABLE": "交付完成", "DELIVERED": "交付完成"})
FOLLOW_STATUS_CN = TDict({"DONE": "已完成", "DOING": "进行中", "TODO": "待开始", "ERROR": "异常"})
FOLLOW_EVENT_CN = TDict({
    "FRAUD_MANUAL_REVIEW": "需要人工审核",
    "FRAUD_CHECK": "开始风控检查",
    "FRAUD_DOCS_REQUESTED": "需提交补充验证材料",
    "FRAUD_REFUSED": "风控审核未通过",
    "ORDER_ACCEPTED": "订单已受理",
    "PAYMENT_INITIATED": "已发起支付",
    "REGISTERED_PAYMENT_INITIATED": "已通过默认支付方式发起扣款",
    "PAYMENT_RECEIVED": "已收到付款",
    "PAYMENT_CONFIRMED": "付款已确认",
    "DELIVERY": "服务部署交付中",
    "INVOICE_IN_PROGRESS": "正在生成账单",
    "INVOICE_SENT": "账单已生成并发送",
})
MAIL_KIND_CN = TDict({"order": "订单", "billing": "账单", "server": "服务器", "security": "安全", "support": "工单", "other": "通知"})
VPS_MANAGER_URLS = {
    "ovh-eu": "https://www.ovh.com/manager/#/vps/",
    "ovh-ca": "https://ca.ovh.com/manager/#/vps/",
    "ovh-us": "https://us.ovhcloud.com/manager/#/vps/",
}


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
    lang = get_lang()

    def detail(key):
        with lang_scope(lang):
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


def _price_cny(price_obj, default_cur: str = "EUR") -> str:
    if not isinstance(price_obj, dict) or price_obj.get("value") is None:
        return ""
    cur = price_obj.get("currencyCode") or default_cur
    return FX.cny(price_obj.get("value"), cur)


def account_overview(c):
    me, me_error = _read(c, "/me")
    debt, debt_error = _read(c, "/me/debtAccount")

    def pm_fields(row):
        ptype = row.get("paymentType") or ""
        status = row.get("status") or ""
        return {
            "id": row.get("paymentMethodId"),
            "type": ptype,
            "typeCn": A.PAY_CN.get(ptype, ptype),
            "subType": row.get("paymentSubType") or "",
            "label": row.get("label") or row.get("description") or "",
            "status": status,
            "statusCn": PM_STATUS_CN.get(status, status),
            "default": bool(row.get("default")),
            "expirationDate": row.get("expirationDate") or "",
            "creationDate": row.get("creationDate") or "",
        }

    def credit_fields(row):
        amt_obj = row.get("amount")
        val, text = A._price(amt_obj)
        expiring = row.get("expiringSummary") or []
        soon = expiring[0] if isinstance(expiring, list) and expiring and isinstance(expiring[0], dict) else {}
        return {
            "name": row.get("balanceName"),
            "type": row.get("type") or "",
            "amount": text,
            "value": val,
            "cny": _price_cny(amt_obj),
            "updated": row.get("lastUpdate") or "",
            "expiringDate": soon.get("expirationDate") or "",
            "expiringAmount": A._price(soon.get("amount"))[1] if soon else None,
        }

    methods = _collection(c, "/me/payment/method", 12, pm_fields)
    methods["rows"].sort(key=lambda r: (not r.get("default"), r.get("status") != "VALID"))
    credit = _collection(c, "/me/credit/balance", 12, credit_fields)

    prepaid = []
    for aid in (A._soft(c, "/me/ovhAccount", []) or [])[:4]:
        acct = A._soft(c, f"/me/ovhAccount/{quote(str(aid), safe='')}", {}) or {}
        if acct:
            bal_val, bal_text = A._price(acct.get("balance"))
            prepaid.append({
                "id": acct.get("ovhAccountId") or str(aid),
                "balance": bal_text,
                "value": bal_val,
                "cny": _price_cny(acct.get("balance")),
                "updated": acct.get("lastUpdate") or "",
                "canBeCredited": acct.get("canBeCredited"),
            })

    me, debt = me or {}, debt or {}
    cur_obj = me.get("currency") if isinstance(me.get("currency"), dict) else {}
    state_raw = me.get("state") or ""
    legal_raw = me.get("legalform") or ""
    full_name = " ".join(x for x in (me.get("firstname"), me.get("name")) if x).strip()
    due_val, due_text = A._price(debt.get("dueAmount"))
    pend_val, pend_text = A._price(debt.get("pendingAmount"))
    todo_val, todo_text = A._price(debt.get("todoAmount"))
    unmat_val, unmat_text = A._price(debt.get("unmaturedAmount"))
    default_pm = next((m for m in methods["rows"] if m.get("default")), None)
    return {
        "profile": {
            "nichandle": me.get("nichandle"),
            "fullName": full_name,
            "email": me.get("email") or "",
            "organisation": me.get("organisation") or "",
            "vat": me.get("vat") or me.get("companyNationalIdentificationNumber") or "",
            "country": me.get("country") or "",
            "city": me.get("city") or "",
            "area": me.get("area") or "",
            "customerCode": me.get("customerCode") or "",
            "ovhSubsidiary": me.get("ovhSubsidiary"),
            "ovhCompany": me.get("ovhCompany") or "",
            "currencyCode": cur_obj.get("code") or "",
            "currencySymbol": cur_obj.get("symbol") or "",
            "legalform": legal_raw,
            "legalCn": LEGAL_CN.get(legal_raw, legal_raw),
            "state": state_raw,
            "stateCn": ACCOUNT_STATE_CN.get(state_raw, state_raw),
            "kycValidated": me.get("kycValidated"),
        },
        "default_pm": default_pm,
        "me_error": me_error,
        "debt_error": debt_error,
        "due": due_text,
        "due_val": due_val,
        "due_cny": _price_cny(debt.get("dueAmount")),
        "pending": pend_text,
        "pending_val": pend_val,
        "todo": todo_text,
        "todo_val": todo_val,
        "unmatured": unmat_text,
        "unmatured_val": unmat_val,
        "methods": methods,
        "credit": credit,
        "prepaid": prepaid,
    }


def billing(c):
    since = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=A.ORDER_DAYS)).isoformat()

    def bill_fields(row):
        tot_obj = row.get("priceWithTax")
        val, text = A._price(tot_obj)
        cur = tot_obj.get("currencyCode") if isinstance(tot_obj, dict) else None
        return {
            "id": row.get("refundId") or row.get("billId"),
            "order": row.get("orderId"),
            "original": row.get("originalBillId"),
            "date": row.get("date"),
            "exTax": A._price(row.get("priceWithoutTax"))[1],
            "tax": A._price(row.get("tax"))[1],
            "total": text,
            "value": val,
            "currency": cur,
            "cny": FX.cny(val, cur) if val is not None and cur else "",
            "pdfUrl": row.get("pdfUrl") or "",
            "url": row.get("url") or "",
        }

    bills = _collection(c, "/me/bill", 25, bill_fields, newest=True, **{"date.from": since})
    refunds = _collection(c, "/me/refund", 25, bill_fields, newest=True, **{"date.from": since})
    for section in (bills, refunds):
        section["rows"].sort(key=lambda row: row["date"] or "", reverse=True)
        vals = [r["value"] for r in section["rows"] if isinstance(r.get("value"), (int, float))]
        curs = {r["currency"] for r in section["rows"] if r.get("currency")}
        if vals and len(vals) == len(section["rows"]) and len(curs) == 1 and all(r.get("currency") for r in section["rows"]):
            cur = next(iter(curs))
            total_v = round(sum(vals), 2)
            section["sumText"] = f"{total_v:.2f} {cur}"
            section["sumCny"] = FX.cny(total_v, cur)
        else:
            section["sumText"], section["sumCny"] = "", ""
    return {"bills": bills, "refunds": refunds, "days": A.ORDER_DAYS}


def _classify_mail(subject: str) -> str:
    s = (subject or "").lower()
    if re.search(r"invoice|facture|bill|payment|paiement|refund|rembours|debt|impay", s):
        return "billing"
    if re.search(r"order|commande|purchase|livraison|deliver", s):
        return "order"
    if re.search(r"password|login|auth|security|2fa|token|credential|fraud|kyc|review", s):
        return "security"
    if re.search(r"ticket|support|assistance|incident", s):
        return "support"
    if re.search(r"server|serveur|vps|ns\d+|reboot|rescue|install|ip|monitoring|alert", s):
        return "server"
    return "other"


def messages(c):
    def mail_fields(row):
        subj = row.get("subject") or ""
        kind = _classify_mail(subj)
        return {"id": row.get("id"), "date": row.get("date"), "subject": subj, "kind": kind, "kindCn": MAIL_KIND_CN[kind]}

    return {"messages": _collection(c, "/me/notification/email/history", 25, mail_fields, newest=True)}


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
    subj = row.get("subject")
    kind = _classify_mail(subj or "")
    return {"id": message_id, "subject": subj, "date": row.get("date"), "body": body,
            "kind": kind, "kindCn": MAIL_KIND_CN[kind], "error": error}


def vps_summary(c, name, *, include_service=False):
    path = "/vps/" + quote(name, safe="")
    info, failure = _read(c, path)
    if failure:
        return {"name": name, "error": failure}
    info = info or {}
    service = A._soft(c, path + "/serviceInfos", {}) or {}
    model = info.get("model") or {}
    ips = A._soft(c, path + "/ips", []) or []
    st = info.get("state") or ""
    svc_st = service.get("status") or ""
    exp = service.get("expiration")
    return {
        "name": name,
        "display": info.get("displayName"),
        "state": st,
        "stateCn": VPS_STATE_CN.get(st, st),
        "zone": info.get("zone") or info.get("cluster"),
        "cluster": info.get("cluster") or "",
        "model": model.get("name"),
        "offer": model.get("offer") or info.get("offerType") or "",
        "version": model.get("version") or "",
        "cores": model.get("vcore") or info.get("vcore"),
        "ram": A._fmt_gb(A._size({"value": model.get("memory") or info.get("memoryLimit"), "unit": "MB"})),
        "disk": A._fmt_gb(model.get("disk")),
        "netboot": info.get("netbootMode") or "",
        "slaMonitoring": info.get("slaMonitoring"),
        "ips": ips[:8],
        "ipCount": len(ips),
        "created": service.get("creation"),
        "expiration": exp,
        "daysLeft": A.days_until(exp),
        "serviceStatus": svc_st,
        "serviceStatusCn": A.SERVICE_STATUS_CN.get(svc_st, svc_st),
        "renew": A.format_renew(service),
        **({"serviceInfo": {"serviceId": service.get("serviceId"), "expiration": exp, "renew": service.get("renew") or {}}}
           if include_service else {}),
    }


def vps_inventory(c, *, include_service=False, limit=A.SERVER_LIMIT):
    names, error = _read(c, "/vps")
    if error:
        return {"vps": {"rows": [], "total": 0, "failed": 0, "error": error}}
    lang = get_lang()

    def detail(name):
        with lang_scope(lang):
            return vps_summary(c, name, include_service=include_service)

    names = sorted(names or [])
    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        rows = list(pool.map(detail, names[:limit]))
    return {"vps": {"rows": rows, "total": len(names), "failed": sum(bool(row.get("error")) for row in rows), "error": ""}}


def order_timeline(c, order_id):
    path = f"/me/order/{order_id}"
    status, error = _read(c, path + "/status")
    if error:
        return {"error": error}
    meta = A._soft(c, path, {}) or {}
    status = A.effective_order_status(status, meta.get("expirationDate"))
    steps_raw, follow_error = _read(c, path + "/followUp")
    events = []
    steps_view = []
    for step in (steps_raw or []):
        if not isinstance(step, dict):
            continue
        sname = step.get("step") or ""
        sstat = step.get("status") or ""
        hist = step.get("history") or []
        if sname:
            dates = [event["date"] for event in hist if isinstance(event, dict) and event.get("date")]
            steps_view.append({
                "step": sname,
                "title": FOLLOW_STEP_CN.get(sname, sname),
                "status": sstat,
                "statusCn": FOLLOW_STATUS_CN.get(sstat, sstat),
                "latest": max(dates, default=None),
            })
        for event in hist:
            if isinstance(event, dict) and event.get("date"):
                lbl = event.get("label") or ""
                known = lbl in FOLLOW_EVENT_CN
                events.append({
                    "date": event.get("date"),
                    "label": lbl,
                    "known": known,
                    "title": FOLLOW_EVENT_CN.get(lbl, event.get("description") or lbl),
                    "description": event.get("description") or "",
                    "step": FOLLOW_STEP_CN.get(sname, sname) if sname else "",
                })
    events.sort(key=lambda row: row["date"], reverse=True)
    payment = (A._soft(c, path + "/payment", {}) or {}) if status not in ("notPaid", "expired") else {}
    items = []
    for did in (A._soft(c, path + "/details", []) or [])[:A.DETAIL_LIMIT]:
        d = A._soft(c, f"{path}/details/{did}", {}) or {}
        if d:
            items.append({
                "description": d.get("description") or "",
                "domain": d.get("domain") or "",
                "quantity": d.get("quantity"),
                "total": A._price(d.get("totalPrice"))[1],
                "detailType": d.get("detailType") or "",
            })
    summary = OS.summarize(items)
    if summary.get("dc"):
        summary["dcLabel"] = E.dc_label(summary["dc"])
    tot_val, tot_text = A._price(meta.get("priceWithTax"))
    cur = (meta.get("priceWithTax") or {}).get("currencyCode") or "EUR" if isinstance(meta.get("priceWithTax"), dict) else "EUR"
    has_fraud = any((e.get("label") or "").startswith("FRAUD_") and e.get("label") != "FRAUD_CHECK" for e in events)
    return {
        "raw_status": status,
        "status": A.ORDER_STATUS_CN.get(status, status),
        "date": meta.get("date"),
        "expiration": meta.get("expirationDate"),
        "url": meta.get("url") or "",
        "amount": tot_text,
        "amount_ex_tax": A._price(meta.get("priceWithoutTax"))[1],
        "tax": A._price(meta.get("tax"))[1],
        "amount_cny": FX.cny(tot_val, cur) if tot_val is not None else "",
        "steps": steps_view,
        "events": events,
        "has_fraud": has_fraud,
        "follow_error": follow_error,
        "payment_date": payment.get("paymentDate"),
        "payment_type": A.PAY_CN.get(payment.get("paymentType"), payment.get("paymentType")),
        "items": items,
        "summary": summary,
    }


def _fmt_bps(rate: float | int | None) -> str:
    if rate is None:
        return "–"
    v = float(rate)
    if v < 1000:
        return f"{v:,.0f} bps"
    if v < 1_000_000:
        return f"{v / 1_000:.1f} Kbps"
    if v < 1_000_000_000:
        return f"{v / 1_000_000:.2f} Mbps"
    return f"{v / 1_000_000_000:.2f} Gbps"


def _fmt_bytes(num_bytes: float | None) -> str:
    if not num_bytes or num_bytes <= 0:
        return "–"
    if num_bytes < 1024 ** 2:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 ** 3:
        return f"{num_bytes / (1024 ** 2):.1f} MB"
    if num_bytes < 1024 ** 4:
        return f"{num_bytes / (1024 ** 3):.2f} GB"
    return f"{num_bytes / (1024 ** 4):.2f} TB"


def _series_stats(series: list[list]) -> dict:
    if not series:
        return {"latest": "–", "peak": "–", "avg": "–", "min": "–", "volume": "–", "count": 0}
    rates = [r for _, r in series]
    est_bits = 0.0
    for i in range(1, len(series)):
        dt_s = series[i][0] - series[i - 1][0]
        if 0 < dt_s <= 86400 * 2:
            est_bits += (series[i][1] + series[i - 1][1]) * 0.5 * dt_s
    return {
        "latest": _fmt_bps(rates[-1]),
        "latestRaw": f"{rates[-1]:,.0f} bps",
        "peak": _fmt_bps(max(rates)),
        "avg": _fmt_bps(sum(rates) / len(rates)),
        "min": _fmt_bps(min(rates)),
        "volume": _fmt_bytes(est_bits / 8.0) if len(series) > 1 else "–",
        "count": len(series),
    }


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
    base = A._owned_server_path(c, name)
    path = base + "/networkInterfaceController"
    macs, error = _read(c, path)
    srv = A._soft(c, base, {}) or {}
    net_specs = A._extract_network_specs(A._soft(c, base + "/specifications/network", {}) or {})

    def interface(mac):
        nic, failure = _read(c, f"{path}/{mac}")
        nic = nic or {}
        kind = nic.get("linkType") or ""
        vni = nic.get("virtualNetworkInterface") or ""
        row = {"mac": mac, "kind": kind, "vni": vni, "up": [], "down": [], "errors": [failure] if failure else []}
        if kind != "private":
            for key, direction in (("up", "upload"), ("down", "download")):
                data, partial = _read(c, f"{path}/{mac}/mrtg", period=period, type=f"traffic:{direction}")
                row[key] = _points(data)
                if partial and partial not in row["errors"]:
                    row["errors"].append(partial)
        row["stats"] = {"down": _series_stats(row["down"]), "up": _series_stats(row["up"])}
        return row

    valid_macs = [mac for mac in (macs or []) if re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", mac)]
    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        rows = list(pool.map(interface, valid_macs[:12]))
    iam = srv.get("iam") or {}
    dc = srv.get("datacenter") or ""
    server_summary = {
        "displayName": iam.get("displayName") or srv.get("displayName") or "",
        "ip": srv.get("ip") or "",
        "datacenter": dc,
        "dcLabel": E.dc_label(dc[:3].lower()) if dc else "",
        "linkSpeed": srv.get("linkSpeed"),
        **net_specs,
    }
    return {"interfaces": rows, "error": error, "server_meta": server_summary}
