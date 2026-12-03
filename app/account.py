"""Read-only view of a user's EXISTING OVH account: recent orders and dedicated servers.

Only GET calls. Per (user, endpoint) results are cached for CACHE_TTL seconds and fetched in the background, so
the page never waits on OVH; the browser polls /api/account until the data is in. Within one fetch at most
WORKERS calls run at the same time (polite to the OVH API rate limits).
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor

import ovh.exceptions as oe

from . import fx as FX
from . import ordersum as OS
from . import ovh_engine as E
from . import specs as S
from .i18n import T, TDict, get_lang, lang_scope, tr

log = logging.getLogger("account")
CACHE_TTL = 300            # s, per user and endpoint
MIN_REFRESH_GAP = 20       # s, manual refresh is ignored while a fetch is younger than this
ORDER_DAYS = 90
ORDER_LIMIT = 25           # newest orders that get full details
SERVER_LIMIT = 50
DETAIL_LIMIT = 24          # order lines per order (OVH lists every item twice: setup + rental)
WORKERS = 4

# full OVH me.order.StatusEnum (+ "expired" defensively); anything else is shown raw
ORDER_STATUS_CN = TDict({"cancelled": "已取消", "cancelling": "取消中", "checking": "核查中", "delivered": "已交付",
                   "delivering": "交付中", "documentsRequested": "需提交资料", "notPaid": "未付款", "unknown": "未知",
                   "expired": "已过期"})
SERVER_STATE_CN = TDict({"ok": "正常", "error": "故障", "hacked": "被入侵", "hackedBlocked": "被入侵·已封锁"})
SERVICE_STATUS_CN = TDict({"ok": "正常", "expired": "已过期", "inCreation": "开通中", "unPaid": "未付款",
                     "pendingDebt": "欠费待付", "autorenewInProgress": "自动续费中", "suspended": "已暂停",
                     "terminated": "已终止", "toRenew": "待续费"})

# OVH payment mean types (me.payment / order payment "paymentType"); unknown values are shown raw
PAY_CN = TDict({"creditCard": "信用卡", "bankAccount": "银行账户", "fidelityAccount": "积分", "ovhAccount": "OVH 余额",
                "credit": "余额", "voucher": "代金券", "mandate": "授权扣款", "debtAccount": "欠款账户", "deposit": "预付款",
                "refund": "退款", "prepaidAccount": "预付账户", "multiple": "多种方式", "cheque": "支票", "transfer": "银行转账",
                "bankTransfer": "银行转账", "alipay": "支付宝", "wechatpay": "微信支付", "paypal": "PayPal",
                "sepaDirectDebit": "SEPA 扣款"})

BANDWIDTH_TYPE_CN = TDict({"included": "套餐内含", "standard": "标准", "improved": "增强", "premium": "高级",
                           "platinum": "白金", "ultimate": "至尊"})
SUPPORT_CN = TDict({"pro": "标准支持", "fastpath": "快速支持", "business": "商业支持", "enterprise": "企业支持"})
BOOT_TYPE_CN = TDict({"harddisk": "本地硬盘", "rescue": "救援系统", "network": "网络引导", "ipxeCustomerScript": "iPXE 脚本",
                      "internal": "内置引导"})
SERVER_TASK_STATUS_CN = TDict({"done": "已完成", "doing": "执行中", "init": "初始化", "todo": "排队中",
                               "customerError": "客户侧错误", "ovhError": "OVH 异常", "cancelled": "已取消"})
SERVER_TASK_FN_CN = TDict({"hardReboot": "硬重启", "reinstallServer": "重装系统", "resetipmi": "重置 IPMI",
                           "testPing": "连通性检测", "testHttp": "HTTP 检测", "changeNetboot": "切换引导方式"})
MANAGER_URLS = {
    "ovh-eu": "https://www.ovh.com/manager/#/dedicated/server/",
    "ovh-ca": "https://ca.ovh.com/manager/#/dedicated/server/",
    "ovh-us": "https://us.ovhcloud.com/manager/#/dedicated/server/",
}


class Denied(Exception):
    """The consumer key is valid but this call is not in its access rules (HTTP 403)."""


class ServerNotFound(Exception):
    pass


class InvalidBoot(Exception):
    pass


class InvalidPublicKey(Exception):
    pass


class InvalidRescueMode(Exception):
    pass


class BootChanged(Exception):
    pass


class RebootInProgress(Exception):
    pass


class RescueMailMissing(Exception):
    pass


class BootSavedRebootUnconfirmed(Exception):
    pass


class InvalidInstallTemplate(Exception):
    pass


class InvalidInstallStorage(ValueError):
    pass


class InstallInProgress(ValueError):
    pass


def _is_denied(e: Exception) -> bool:
    if isinstance(e, (oe.NotGrantedCall, oe.Forbidden)):
        return True
    if isinstance(e, (oe.InvalidKey, oe.InvalidCredential, oe.NotCredential)):
        return False
    resp = getattr(e, "response", None)
    return isinstance(e, oe.APIError) and getattr(resp, "status_code", 0) == 403


def _get(c, path, **kw):
    try:
        return c.get(path, **kw)
    except Exception as e:
        if _is_denied(e):
            raise Denied(str(e).splitlines()[0] if str(e) else "403") from None
        raise


def _soft(c, path, default=None):
    """Optional sub-resource: a 404 / missing right only blanks this field."""
    try:
        return c.get(path)
    except Exception:
        return default


def _price(p):
    if not isinstance(p, dict):
        return None, None
    return p.get("value"), p.get("text") or (f"{p.get('value')} {p.get('currencyCode', '')}".strip() if p.get("value") is not None else None)


def _size(v):
    """{'unit': 'MB', 'value': 65536} -> GB number; disk sizes may come in GB already."""
    if not isinstance(v, dict) or v.get("value") is None:
        return None
    val, unit = float(v["value"]), (v.get("unit") or "").upper()
    return {"MB": val / 1024, "GB": val, "TB": val * 1000, "B": val / 1024 ** 3}.get(unit, val)


def _fmt_gb(gb):
    if gb is None:
        return None
    if gb >= 1000:
        t = gb / 1000
        return f"{t:.1f}".rstrip("0").rstrip(".") + " TB"
    return f"{gb:.0f} GB"


def _bw(v):
    if not isinstance(v, dict) or v.get("value") is None:
        return None
    unit = v.get("unit") or "Mbps"
    val = v["value"]
    if unit == "Mbps" and val >= 1000:
        return f"{val / 1000:g} Gbps"
    return f"{val:g} {unit}"


def _extract_network_specs(network: dict) -> dict:
    bandwidth = network.get("bandwidth") or {}
    vrack = network.get("vrack") or {}
    traffic = network.get("traffic") or {}
    routing = network.get("routing") or {}
    btype = bandwidth.get("type") or ""
    return {
        "bandwidthOut": _bw(bandwidth.get("OvhToInternet")),
        "bandwidthIn": _bw(bandwidth.get("InternetToOvh")),
        "bandwidthType": btype,
        "bandwidthTypeCn": BANDWIDTH_TYPE_CN.get(btype, btype),
        "vrackBw": _bw(vrack.get("bandwidth")),
        "vrackType": vrack.get("type") or "",
        "gateway": ((routing.get("ipv4") or {}).get("gateway") or ""),
        "ipv6": ((routing.get("ipv6") or {}).get("ip") or ""),
        "trafficOutQuota": _fmt_gb(_size(traffic.get("outputQuotaSize"))),
        "trafficOutUsed": _fmt_gb(_size(traffic.get("outputQuotaUsed"))),
        "trafficInQuota": _fmt_gb(_size(traffic.get("inputQuotaSize"))),
        "trafficInUsed": _fmt_gb(_size(traffic.get("inputQuotaUsed"))),
        "isThrottled": bool(traffic.get("isThrottled")) if traffic.get("isThrottled") is not None else False,
    }


def fetch_public_bandwidth(c, name: str) -> dict:
    network = _soft(c, f"/dedicated/server/{name}/specifications/network", {}) or {}
    specs = _extract_network_specs(network)
    return {"bandwidthOut": specs["bandwidthOut"], "bandwidthIn": specs["bandwidthIn"], "bandwidthType": specs["bandwidthType"]}


def format_renew(si: dict) -> str:
    renew = (si or {}).get("renew") or {}
    if renew.get("deleteAtExpiration"):
        return T("到期删除")
    if renew.get("automatic"):
        return T("自动续费") + (T(" · 每 {0} 个月", renew["period"]) if renew.get("period") else "")
    if renew.get("manualPayment") or si:
        return T("手动续费")
    return ""


def days_until(date_str: str | None) -> int | None:
    if not date_str:
        return None
    try:
        target = dt.date.fromisoformat(str(date_str)[:10])
        return (target - dt.datetime.now(dt.timezone.utc).date()).days
    except ValueError:
        return None


# ---------------------------------------------------------------- orders
def effective_order_status(status, expiration, now=None):
    if status != "notPaid":
        return status
    deadline = _parse_iso_dt(expiration)
    if deadline is None:
        return status
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=dt.timezone.utc)
    return "expired" if deadline <= (now or dt.datetime.now(dt.timezone.utc)) else status


def fetch_order(c, oid) -> dict:
    o = _soft(c, f"/me/order/{oid}", {}) or {}
    st = effective_order_status(_soft(c, f"/me/order/{oid}/status"), o.get("expirationDate"))
    items = []
    for did in (_soft(c, f"/me/order/{oid}/details", []) or [])[:DETAIL_LIMIT]:
        d = _soft(c, f"/me/order/{oid}/details/{did}", {}) or {}
        items.append({"description": d.get("description") or "", "domain": d.get("domain") or "",
                      "quantity": d.get("quantity"), "total": _price(d.get("totalPrice"))[1],
                      "detailType": d.get("detailType") or ""})
    summary = OS.summarize(items)
    if summary.get("dc"):
        summary["dcLabel"] = E.dc_label(summary["dc"])
    pay = _soft(c, f"/me/order/{oid}/payment") if st not in ("notPaid", "cancelled", "expired") else None
    v, text = _price(o.get("priceWithTax"))
    return {"orderId": oid, "date": o.get("date"), "expiration": o.get("expirationDate"),
            "amount": v, "amountText": text, "amountExTax": _price(o.get("priceWithoutTax"))[1],
            "amountCny": FX.cny(v, (o.get("priceWithTax") or {}).get("currencyCode") or "EUR"),
            "status": st, "statusCn": ORDER_STATUS_CN.get(st, st or T("未知")), "url": o.get("url"),
            "paid": bool(pay and pay.get("paymentDate")),
            "payment": {"type": pay.get("paymentType"), "date": pay.get("paymentDate")} if pay else None,
            "items": items, "summary": summary}


def fetch_orders(c, pool) -> dict:
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=ORDER_DAYS)).date().isoformat()
    ids = _get(c, "/me/order", **{"date.from": since}) or []
    ids = sorted(ids, reverse=True)
    lang = get_lang()   # pool threads don't inherit the request's language (status texts came out in English)

    def one(oid):
        with lang_scope(lang):
            return fetch_order(c, oid)
    rows = list(pool.map(one, ids[:ORDER_LIMIT]))
    rows.sort(key=lambda r: r.get("date") or "", reverse=True)
    return {"total": len(ids), "shown": len(rows), "days": ORDER_DAYS, "rows": rows}


# ---------------------------------------------------------------- servers
def _disk_group_summary(group):
    count, size = group.get("numberOfDisks"), _fmt_gb(_size(group.get("diskSize")))
    disk_type = (group.get("diskType") or "").upper()
    raid = group.get("defaultHardwareRaidType") or group.get("raidController") or ""
    return " ".join(part for part in (f"{count}×{size}" if count and size else size, disk_type,
                                      f"({raid})" if raid and raid not in ("N/A", "none") else "") if part)


def _install_disk_layout(hardware):
    groups = {}
    for group in hardware.get("diskGroups") or []:
        group_id = group.get("diskGroupId")
        if type(group_id) is not int or group_id <= 0 or group_id in groups:
            return {}
        groups[group_id] = _disk_group_summary(group)
    if not groups:
        return {}
    default = hardware.get("defaultDiskGroupId")
    default = default if type(default) is int and default in groups else None
    layout = {"groups": dict(sorted(groups.items())), "default": default}
    layout["revision"] = hashlib.sha256(json.dumps(layout, sort_keys=True).encode()).hexdigest()
    return layout


def fetch_server(c, name, *, include_hardware: bool = False, include_install: bool = False) -> dict:
    s = _get(c, f"/dedicated/server/{name}") or {}
    si = _soft(c, f"/dedicated/server/{name}/serviceInfos", {}) or {}
    hw = _soft(c, f"/dedicated/server/{name}/specifications/hardware", {}) or {}
    network = _soft(c, f"/dedicated/server/{name}/specifications/network", {}) or {}
    net_specs = _extract_network_specs(network)
    ips = _soft(c, f"/dedicated/server/{name}/ips", []) or []
    disks = [_disk_group_summary(group) for group in hw.get("diskGroups") or []]
    cpu = hw.get("processorName") or ""
    cores = hw.get("coresPerProcessor") and (hw.get("coresPerProcessor") * (hw.get("numberOfProcessors") or 1))
    threads = hw.get("threadsPerProcessor") and (hw.get("threadsPerProcessor") * (hw.get("numberOfProcessors") or 1))
    renew_cn = format_renew(si)
    iam = s.get("iam") or {}
    sup = s.get("supportLevel") or ""
    exp = si.get("expiration")
    overview = {"name": s.get("name") or name, "displayName": iam.get("displayName") or s.get("displayName") or "",
            "reverse": s.get("reverse") or "", "state": s.get("state"), "stateCn": SERVER_STATE_CN.get(s.get("state"), s.get("state") or T("未知")),
            "datacenter": s.get("datacenter") or "", "dcLabel": E.dc_label((s.get("datacenter") or "")[:3].lower()) if s.get("datacenter") else "",
            "region": s.get("region") or "", "serverId": s.get("serverId"),
            "os": s.get("os") or "", "ip": s.get("ip") or "", "ips": [x for x in ips if x.split("/")[0] != s.get("ip")][:8], "ipCount": max(len(ips), 1 if s.get("ip") else 0),
            "commercialRange": s.get("commercialRange") or "", "rack": s.get("rack") or "", "monitoring": s.get("monitoring"),
            "noIntervention": s.get("noIntervention"), "professionalUse": s.get("professionalUse"),
            "supportLevel": sup, "supportCn": SUPPORT_CN.get(sup, sup),
            "rescueMail": s.get("rescueMail") or "", "rootDevice": s.get("rootDevice") or "", "powerState": s.get("powerState") or "",
            "linkSpeed": s.get("linkSpeed"), "bootId": s.get("bootId"), "description": hw.get("description") or "",
            "arch": hw.get("processorArchitecture") or "", "motherboard": hw.get("motherboard") or "",
            "bootMode": hw.get("bootMode") or "", "formFactor": hw.get("formFactor") or "",
            "cpu": cpu, "cores": cores, "threads": threads, "ram": _fmt_gb(_size(hw.get("memorySize"))), "disks": disks,
            **net_specs,
            "created": si.get("creation"), "expiration": exp, "daysLeft": days_until(exp),
            "engagedUpTo": si.get("engagedUpTo") or "", "contactAdmin": si.get("contactAdmin") or "",
            "serviceStatus": si.get("status"),
            "serviceStatusCn": SERVICE_STATUS_CN.get(si.get("status"), si.get("status") or ""), "renew": renew_cn}
    if include_hardware:
        overview.update(serviceId=si.get("serviceId"), hardware=S.actual(hw, s),
                        serviceInfo={"serviceId": si.get("serviceId"), "expiration": exp, "renew": si.get("renew") or {}})
    if include_install:
        overview["install_layout"] = _install_disk_layout(hw)
    return overview


def _owned_server_path(c, name: str) -> str:
    if name not in (_get(c, "/dedicated/server") or []):
        raise ServerNotFound(name)
    return f"/dedicated/server/{name}"


def fetch_server_for_comparison(c, name):
    _owned_server_path(c, name)
    return fetch_server(c, name, include_hardware=True)


def _debian_templates(result: dict) -> list[str]:
    return [name for name in result.get("ovh", []) if isinstance(name, str) and re.fullmatch(r"debian\d+_64", name)]


def _public_ssh_key(value: str) -> str:
    if not isinstance(value, str) or len(value) > 4096:
        raise InvalidPublicKey()
    key = value.strip()
    parts = key.split(maxsplit=2)
    if "\n" in key or "\r" in key or len(parts) < 2 or not re.fullmatch(r"ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)", parts[0]):
        raise InvalidPublicKey()
    try:
        raw = base64.b64decode(parts[1], validate=True)
    except ValueError:
        raise InvalidPublicKey() from None
    algorithm = parts[0].encode("ascii")
    if len(raw) <= 4 + len(algorithm) or int.from_bytes(raw[:4], "big") != len(algorithm) or raw[4:4 + len(algorithm)] != algorithm:
        raise InvalidPublicKey()
    return " ".join(parts[:2])


def _parse_iso_dt(val) -> dt.datetime | None:
    if not isinstance(val, str) or not val:
        return None
    try:
        return dt.datetime.fromisoformat(val)
    except ValueError:
        return None


def fetch_server_detail(c, name: str) -> dict:
    path = _owned_server_path(c, name)
    server = fetch_server(c, name, include_hardware=True, include_install=True)
    boots = []
    current_boot = None
    for bid in (_soft(c, path + "/boot", []) or [])[:20]:
        boot = _soft(c, f"{path}/boot/{bid}")
        if boot:
            btype = boot.get("bootType") or ""
            item = {"id": bid, "label": boot.get("description") or btype or str(bid),
                    "bootType": btype, "bootTypeCn": BOOT_TYPE_CN.get(btype, btype),
                    "kernel": boot.get("kernel") or "", "rescue": btype == "rescue"}
            boots.append(item)
            if bid == server.get("bootId"):
                current_boot = item
    tasks = []
    for tid in sorted(_soft(c, path + "/task", []) or [], reverse=True)[:10]:
        task = _soft(c, f"{path}/task/{tid}")
        if task:
            fn = task.get("function") or ""
            st = task.get("status") or ""
            tasks.append({"id": tid, "function": fn, "functionCn": SERVER_TASK_FN_CN.get(fn, fn),
                          "status": st, "statusCn": SERVER_TASK_STATUS_CN.get(st, st),
                          "comment": task.get("comment") or "",
                          "started": _parse_iso_dt(task.get("startDate")),
                          "done": _parse_iso_dt(task.get("doneDate")),
                          "updated": _parse_iso_dt(task.get("lastUpdate"))})
    templates = _debian_templates(_soft(c, path + "/install/compatibleTemplates", {}) or {})
    last_reboot = next((task for task in tasks if task["function"] == "hardReboot"), None)
    return {"server": server, "boots": boots, "current_boot": current_boot, "tasks": tasks,
            "last_reboot": last_reboot, "install_templates": templates}


def change_server_boot(c, name: str, boot_id: int, rescue_key: str = "") -> None:
    path = _owned_server_path(c, name)
    if boot_id not in (_get(c, path + "/boot") or []):
        raise InvalidBoot(boot_id)
    changes = {"bootId": boot_id}
    if rescue_key:
        boot = _get(c, f"{path}/boot/{boot_id}") or {}
        if boot.get("bootType") != "rescue":
            raise InvalidRescueMode()
        changes["rescueSshKey"] = _public_ssh_key(rescue_key)
    try:
        c.put(path, **changes)
    except Exception as e:
        if _is_denied(e):
            raise Denied() from None
        raise


def request_server_reboot(c, name: str) -> int | None:
    path = _owned_server_path(c, name)
    return _reboot(c, path)


def _reboot(c, path: str) -> int | None:
    try:
        result = c.post(path + "/reboot") or {}
    except Exception as e:
        if _is_denied(e):
            raise Denied() from None
        raise
    return result.get("taskId")


def switch_boot_and_reboot(c, name: str, current_boot: int, target_boot: int, rescue_key: str = "") -> int | None:
    path = _owned_server_path(c, name)
    current = _get(c, path) or {}
    if current.get("bootId") != current_boot:
        raise BootChanged()
    if target_boot not in (_get(c, path + "/boot") or []):
        raise InvalidBoot(target_boot)
    target = _get(c, f"{path}/boot/{target_boot}") or {}
    mode = target.get("bootType")
    if mode not in ("rescue", "harddisk") or (rescue_key and mode != "rescue"):
        raise InvalidRescueMode()
    tasks = _get(c, path + "/task", function="hardReboot") or []
    if tasks and (_get(c, f"{path}/task/{max(tasks)}") or {}).get("status") in ("todo", "init", "doing"):
        raise RebootInProgress()
    changes = {"bootId": target_boot}
    if mode == "rescue":
        if rescue_key:
            changes["rescueSshKey"] = _public_ssh_key(rescue_key)
        else:
            contact = (_get(c, "/me") or {}).get("email") or ""
            if not isinstance(contact, str) or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", contact):
                raise RescueMailMissing()
            changes["rescueMail"] = contact
    try:
        c.put(path, **changes)
    except Exception as e:
        if _is_denied(e):
            raise Denied() from None
        raise
    try:
        return _reboot(c, path)
    except Exception as e:
        raise BootSavedRebootUnconfirmed() from e


def request_debian_install(c, name: str, system: str, public_key: str, *,
                           disk_group: int | None = None, disk_revision: str = "",
                           keep_other_groups: bool = False, storage_json: str = "", partition_scheme: str = "") -> int | None:
    path = _owned_server_path(c, name)
    templates = _debian_templates(_get(c, path + "/install/compatibleTemplates") or {})
    if system not in templates:
        raise InvalidInstallTemplate()
    payload = {"operatingSystem": system, "customizations": {"sshKey": _public_ssh_key(public_key)}}
    if disk_group is not None or disk_revision or keep_other_groups or storage_json or partition_scheme:
        hardware = _get(c, path + "/specifications/hardware") or {}
        layout = _install_disk_layout(hardware)
        if not layout or disk_revision != layout["revision"] or disk_group not in layout["groups"]:
            raise InvalidInstallStorage()
        if storage_json or partition_scheme:
            from .install_storage import compile_options
            custom = compile_options(c, path, system, hardware, disk_group, storage_json, partition_scheme)
        else:
            custom = {"partitioning": {"schemeName": "default"}}
        payload["storage"] = [{"diskGroupId": disk_group, **custom}]
        if keep_other_groups:
            payload["storage"].extend({"diskGroupId": group, "erase": False}
                                      for group in layout["groups"] if group != disk_group)
    tasks = _get(c, path + "/task", function="reinstallServer") or []
    if tasks:
        latest = _get(c, f"{path}/task/{max(tasks)}") or {}
        if latest.get("status") in ("todo", "init", "doing"):
            raise InstallInProgress()
    try:
        result = c.post(path + "/reinstall", **payload) or {}
    except Exception as e:
        if _is_denied(e):
            raise Denied() from None
        raise
    return result.get("taskId")


def fetch_servers(c, pool, limit=SERVER_LIMIT) -> dict:
    names = sorted(_get(c, "/dedicated/server") or [])
    lang = get_lang()

    def one(n):
        try:
            with lang_scope(lang):
                return fetch_server(c, n, include_hardware=True)
        except Denied:
            raise
        except Exception as e:
            return {"name": n, "error": f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"}
    rows = list(pool.map(one, names[:limit]))
    return {"total": len(names), "shown": len(rows), "rows": rows}


def server_directory_entry(row: dict) -> dict:
    return {"name": row["name"], "ip": row.get("ip") or "", "displayName": row.get("displayName") or "",
            "datacenter": row.get("datacenter") or "", "model": row.get("model") or row.get("commercialRange") or ""}


def fetch_server_directory(c) -> list[dict]:
    """List owned machines and only the metadata needed to switch between them."""
    names = sorted(_get(c, "/dedicated/server") or [])

    def entry(name):
        row = _soft(c, f"/dedicated/server/{name}", {}) or {}
        display = (row.get("iam") or {}).get("displayName") or row.get("displayName")
        return server_directory_entry({**row, "name": name, "displayName": display})

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        entries = list(pool.map(entry, names[:SERVER_LIMIT]))
    return entries + [server_directory_entry({"name": name}) for name in names[SERVER_LIMIT:]]


def fetch_account(endpoint: str, creds: tuple[str, str, str]) -> dict:
    """One endpoint, both sections. Each section fails independently (denied / error)."""
    t0 = time.time()
    c = E.make_client(endpoint, *creds, timeout=(5, 20))
    out = {"endpoint": endpoint, "nichandle": None, "orders": None, "servers": None, "denied": [], "errors": {}}
    try:
        me = _get(c, "/me")
        out["nichandle"] = me.get("nichandle")
    except Denied as e:
        out["denied"].append("me"); out["errors"]["me"] = str(e)
    except Exception as e:
        kind = "invalid" if E.is_auth_error(e) else "error"
        out["errors"]["me"] = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
        out["authInvalid"] = kind == "invalid"
        out["ms"] = int((time.time() - t0) * 1000)
        return out
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for key, fn in (("orders", fetch_orders), ("servers", fetch_servers)):
            try:
                out[key] = fn(c, pool)
            except Denied as e:
                out["denied"].append(key); out["errors"][key] = str(e)
            except Exception as e:
                log.warning("account %s %s: %s", endpoint, key, e)
                out["errors"][key] = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
    if out["orders"] and out["servers"]:
        orders_by_server = {}
        for order in out["orders"]["rows"]:
            summary = order["summary"]
            if summary.get("kind") == "server" and summary.get("domain") and summary.get("model"):
                orders_by_server.setdefault(summary["domain"], order)
        for server in out["servers"]["rows"]:
            if order := orders_by_server.get(server["name"]):
                server["model"] = order["summary"]["model"]
                server["orderId"] = order["orderId"]
    out["ms"] = int((time.time() - t0) * 1000)
    return out


# ---------------------------------------------------------------- background cache
class AccountCache:
    def __init__(self):
        self.s: dict[tuple[int, str, str], dict] = {}

    def snapshot(self, user_id: int, endpoint: str) -> dict:
        """Read a previously fetched account without scheduling a provider request."""
        rows = (entry for (uid, ep, _), entry in self.s.items()
                if uid == user_id and ep == endpoint and entry["data"] is not None)
        return max(rows, key=lambda entry: entry["ts"], default={})

    def server_directory(self, user_id: int, endpoint: str) -> list[dict] | None:
        for (uid, ep, _), cached in self.s.items():
            if (uid, ep) != (user_id, endpoint) or time.time() - cached["ts"] > CACHE_TTL:
                continue
            servers = (cached["data"] or {}).get("servers")
            if servers and servers["shown"] == servers["total"]:
                return [server_directory_entry(row) for row in servers["rows"]]
        return None

    def get(self, user_id: int, endpoint: str, creds, refresh: bool = False) -> dict:
        """Return the cached entry immediately; start a background fetch when missing, stale or refreshed."""
        key = (user_id, endpoint, get_lang())   # cached text is rendered in the reader's language
        e = self.s.setdefault(key, {"data": None, "ts": 0.0, "task": None, "started": 0.0, "billing": {}})
        now = time.time()
        running = e["task"] is not None and not e["task"].done()
        stale = now - e["ts"] > CACHE_TTL
        if not running and (e["data"] is None or stale or (refresh and now - e["started"] > MIN_REFRESH_GAP)):
            e["started"] = now
            e["task"] = asyncio.create_task(self._fetch(e, endpoint, creds))
            running = True
        return {"endpoint": endpoint, "loading": running, "data": e["data"], "billing": e["billing"],
                "fetchedAt": e["ts"] or None, "age": int(now - e["ts"]) if e["ts"] else None}

    async def _fetch(self, e, endpoint, creds):
        try:
            data = await asyncio.to_thread(fetch_account, endpoint, creds)
        except Exception as ex:  # never let a fetch kill the cache entry
            data = {"endpoint": endpoint, "errors": {"me": f"{type(ex).__name__}: {ex}"}, "denied": []}
        e["data"], e["ts"] = data, time.time()
        rows = (data.get("servers") or {}).get("rows") or []
        if rows:
            from .hardware_compare import billing_inventory
            try:
                e["billing"] = await asyncio.to_thread(billing_inventory, endpoint, creds, rows, e["billing"])
            except Exception:
                log.exception("could not read billing configurations for %s", endpoint)
        else:
            e["billing"] = {}

    def drop_user(self, user_id: int) -> None:
        for k in [k for k in self.s if k[0] == user_id]:
            self.s.pop(k, None)


cache = AccountCache()
