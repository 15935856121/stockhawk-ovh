"""Account-scoped OVH service inspection and explicit VPS power actions."""
import ipaddress
import re
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlsplit

from . import account as A
from . import fx as FX
from . import ovh_views as OV
from .i18n import T, TDict

SERVER_SECTIONS = TDict({"maintenance": "维护与安装", "network": "网络与防护", "ip": "IP 与 DNS",
                         "options": "备份与服务选项"})
VPS_ACTIONS = TDict({"start": "开机", "stop": "关机", "reboot": "重启服务器", "createSnapshot": "创建 VPS 快照"})
VPS_MAINTENANCE = TDict({"system": "系统与快照", "dns": "反向 DNS"})
RENEW_MODES = TDict({"automatic": "自动续费", "manual": "手动续费"})
CONSOLE_DOMAINS = ("ovh.net", "ovh.com", "ovhcloud.com")


class InvalidServiceAction(ValueError):
    pass


def _heading(title, rows=None, error="", failed=0):
    return {"title": title, "rows": rows or [], "error": error, "failed": failed}


def _scalar(value):
    if isinstance(value, dict) and (num := value.get("value")) is not None:
        return " ".join(str(x) for x in (num, value.get("unit")) if x is not None)
    return value if isinstance(value, (str, int, float, bool)) else None


def _fields(row, fields):
    return [(_title, value) for key, _title in fields if (value := _scalar(row.get(key))) is not None and value != ""]


def _object(c, root, suffix, title, fields):
    row, error = OV._read(c, root + suffix)
    values = _fields(row, fields) if isinstance(row, dict) else []
    return _heading(title, [values] if values else [], error)


def _values(c, root, suffix, title, label):
    data, error = OV._read(c, root + suffix)
    rows = [[(label, value)] for item in (data or []) if (value := _scalar(item)) is not None]
    return _heading(title, rows[:30], error)


def _details(c, root, suffix, title, fields, limit=10):
    items = OV._collection(c, root + suffix, limit, lambda record: _fields(record, fields), newest=True)
    return _heading(title, list(filter(None, items["rows"])), items["error"], items["failed"])


def server_inspection(c, name, section):
    root = A._owned_server_path(c, name)
    if section == "maintenance":
        return [
            _ongoing(c, root),
            _installation(c, root),
            _details(c, root, "/plannedIntervention", T("计划维护"),
                     [("type", T("类型")), ("status", T("状态")), ("wantedStartDate", T("计划开始")), ("expectedEndDate", T("预计结束"))]),
            _details(c, root, "/intervention", T("维护记录"), [("type", T("类型")), ("date", T("时间"))]),
            _bios(c, root),
        ]


def server_network_panels(c, root):
    return [
        _object(c, root, "/features/firewall", T("防火墙"),
                [("enabled", T("已启用")), ("mode", T("模式")), ("model", T("型号"))]),
        _object(c, root, "/burst", T("突发带宽"), [("status", T("状态")), ("capacity", T("带宽"))]),
        _values(c, root, "/virtualNetworkInterface", T("虚拟网卡"), T("编号")),
    ]


def server_options(c, root):
    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        (bandwidth, bandwidth_error), (traffic, traffic_error), (backup, backup_error), (ips, ip_error) = pool.map(
            lambda key: OV._read(c, f"{root}/orderable/{key}"), ("bandwidth", "traffic", "backupStorage", "ip"))
    ip_fields = [("type", T("类型")), ("number", T("可路由前缀数")), ("ipNumber", T("可路由地址数")),
                 ("included", T("已包含")), ("optionRequired", T("所需附加选项"))]
    ip_rows = []
    for family, label in (("ipv4", "IPv4"), ("ipv6", "IPv6")):
        for record in (ips or {}).get(family) or []:
            if isinstance(record, dict):
                ip_rows.append([(T("地址族"), label), *_fields(record, ip_fields),
                                *_option_values(record, [("blockSizes", T("地址块大小"), "")])])
    return [
        _details(c, root, "/option", T("服务附加选项"), [("option", T("名称")), ("state", T("状态"))]),
        _eligible_options(T("可升级公网带宽"), bandwidth, bandwidth_error, [
            ("premium", "Premium", "Mbps"), ("platinum", "Platinum", "Mbps"), ("ultimate", "Ultimate", "Mbps"),
        ]),
        _eligible_options(T("可升级流量"), traffic, traffic_error, [("traffic", T("流量选项"), "")]),
        _eligible_options(T("可订购备份容量"), backup, backup_error, [("capacities", T("容量"), "GB")]),
        _heading(T("可订购附加 IP"), ip_rows, ip_error),
    ]


def _option_values(record, fields):
    return [(label, ", ".join(f"{value} {unit}".strip() for value in record[key]))
            for key, label, unit in fields if isinstance(record.get(key), list) and record[key]]


def _eligible_options(title, record, error, fields):
    row = record or {}
    values = _fields(row, [("orderable", T("可订购"))]) + _option_values(row, fields)
    return _heading(title, [values] if values else [], error)


def _installation(c, root):
    status, error = OV._read(c, root + "/install/status")
    fields = [("comment", T("阶段")), ("status", T("状态")), ("error", T("错误"))]
    rows = [_fields(step, fields) for step in (status or {}).get("progress") or [] if isinstance(step, dict)]
    elapsed = (status or {}).get("elapsedTime")
    if type(elapsed) is int and elapsed >= 0:
        rows.insert(0, [(T("已耗时"), T("{0} 分 {1} 秒", *divmod(elapsed, 60)))])
    return _heading(T("重装进度"), list(filter(None, rows)), error)


def _ongoing(c, root):
    tasks, error = OV._read(c, root + "/ongoing")
    fields = [("description", T("说明")), ("todoDate", T("计划开始"))]
    rows = [_fields(task, fields) for task in tasks or [] if isinstance(task, dict)]
    return _heading(T("进行中的维护任务"), list(filter(None, rows)), error)


def _bios(c, root):
    status, error = OV._read(c, root + "/biosSettings")
    bios = (status or {}).get("supportedSettings") or {}
    return _heading("BIOS", [_fields(bios, [("sgx", T("支持 Intel SGX"))])] if "sgx" in bios else [], error)


def _vps_path(c, name):
    if name not in (A._get(c, "/vps") or []):
        raise A.ServerNotFound(name)
    return "/vps/" + quote(name, safe="")


def vps_detail(c, name):
    root = _vps_path(c, name)
    display = OV.vps_summary(c, name)
    sections = [
        _object(c, root, "/images/current", T("操作系统"), [("name", T("名称"))]),
        _object(c, root, "/automatedBackup", T("自动备份"), [("state", T("状态")), ("schedule", T("时间")), ("rotation", T("保留数量"))]),
        _object(c, root, "/snapshot", T("VPS 快照"), [("creationDate", T("创建时间")), ("description", T("描述")), ("region", T("区域"))]),
        _details(c, root, "/tasks", T("最近的 OVH 任务"),
                 [("type", T("操作")), ("state", T("状态")), ("progress", T("进度")), ("date", T("时间"))]),
        _values(c, root, "/secondaryDnsDomains", T("辅助 DNS"), T("域名")),
        _values(c, root, "/option", T("服务附加选项"), T("名称")),
    ]
    return {"vps": display, "panels": sections}


def request_vps_action(c, name, action, description=""):
    if action not in VPS_ACTIONS:
        raise ValueError(action)
    root = _vps_path(c, name)
    try:
        params = {"description": description} if action == "createSnapshot" else {}
        task = c.post(f"{root}/{action}", **params) or {}
    except Exception as e:
        if A._is_denied(e):
            raise A.Denied() from None
        raise
    return task.get("id")


def _image(c, root, image_id):
    return OV._read(c, f"{root}/images/available/{quote(image_id, safe='')}")[0] or {}


def _address(c, root, address):
    data, error = OV._read(c, f"{root}/ips/{quote(address, safe=':')}")
    return {"address": address, "reverse": (data or {}).get("reverse") or "", "error": error}


def vps_maintenance(c, name, tab):
    root = _vps_path(c, name)
    if tab == "dns":
        addresses, error = OV._read(c, root + "/ips")
        with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
            rows = list(pool.map(lambda address: _address(c, root, address), (addresses or [])[:24]))
        return {"addresses": rows, "error": error}
    ids, image_error = OV._read(c, root + "/images/available")
    keys, _ = OV._read(c, "/me/sshKey")
    snapshot, snapshot_error = OV._read(c, root + "/snapshot")
    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        images = [{"id": image_id, "name": image.get("name") or image_id}
                  for image_id, image in zip(ids or [], pool.map(lambda image_id: _image(c, root, image_id), ids or []))]
    return {"images": sorted(images, key=lambda image: image["name"].casefold()), "ssh_keys": sorted(keys or []),
            "snapshot": snapshot or {}, "snapshot_error": snapshot_error, "image_error": image_error}


def request_vps_rebuild(c, name, image_id, ssh_key, public_key=""):
    root = _vps_path(c, name)
    if not image_id or image_id not in (A._get(c, root + "/images/available") or []):
        raise InvalidServiceAction(T("OVH 当前未向这台 VPS 提供所选镜像。"))
    data = {"imageId": image_id}
    if ssh_key and public_key:
        raise InvalidServiceAction(T("请选择已登记的密钥或粘贴公钥，两者选一。"))
    if ssh_key:
        if ssh_key not in (A._get(c, "/me/sshKey") or []):
            raise InvalidServiceAction(T("请选择 OVH 账户已登记的 SSH 密钥。"))
        data["sshKey"] = ssh_key
    if public_key:
        try:
            data["publicSshKey"] = A._public_ssh_key(public_key)
        except A.InvalidPublicKey:
            raise InvalidServiceAction(T("请粘贴一行有效的 OpenSSH 公钥")) from None
    return (_write(c.post, root + "/rebuild", **data) or {}).get("id")


def request_vps_snapshot_change(c, name, action, snapshot_id):
    root = _vps_path(c, name) + "/snapshot"
    snapshot = A._get(c, root) or {}
    if not snapshot_id or not snapshot.get("id") or str(snapshot["id"]) != snapshot_id:
        raise InvalidServiceAction(T("VPS 快照已变化，请刷新后重新确认。"))
    if action == "restore":
        return (_write(c.post, root + "/revert") or {}).get("id")
    if action == "delete":
        return (_write(c.delete, root) or {}).get("id")
    raise ValueError(action)


def change_vps_reverse(c, name, address, reverse):
    root = _vps_path(c, name)
    try:
        ip = ipaddress.ip_address(address)
        if isinstance(ip, ipaddress.IPv6Address) and ip.scope_id is not None:
            raise ValueError()
    except ValueError:
        raise InvalidServiceAction(T("请选择这台 VPS 的 IP 地址。")) from None
    addresses = A._get(c, root + "/ips") or []
    owned = next((value for value in addresses if ipaddress.ip_address(value) == ip), None)
    if owned is None:
        raise InvalidServiceAction(T("请选择这台 VPS 的 IP 地址。"))
    _write(c.put, f"{root}/ips/{quote(owned, safe=':')}", reverse=_hostname(reverse, allow_empty=True))


def _hostname(value, *, allow_empty=False):
    raw = value.strip()
    hostname = raw.removesuffix(".").lower()
    try:
        hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError:
        raise InvalidServiceAction(T("请输入有效的 DNS 主机名。")) from None
    if not raw and not allow_empty:
        raise InvalidServiceAction(T("请输入有效的 DNS 主机名。"))
    if raw and (len(hostname) > 253 or "." not in hostname or not any(ch.isalpha() for ch in hostname)
                     or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in hostname.split("."))):
        raise InvalidServiceAction(T("请输入有效的 DNS 主机名。"))
    return hostname


def _write(method, path, **params):
    try:
        return method(path, **params)
    except Exception as exc:
        if A._is_denied(exc):
            raise A.Denied() from None
        raise


def open_console(c, name, kind, source_ip):
    if kind == "vps":
        value = _write(c.post, _vps_path(c, name) + "/getConsoleUrl")
    else:
        root = A._owned_server_path(c, name)
        path = root + "/features/ipmi"
        ipmi = A._get(c, path) or {}
        supported = ipmi.get("supportedFeatures") or {}
        access = next((key for key in ("kvmipHtml5URL", "serialOverLanURL") if supported.get(key) is True), None)
        if not access:
            raise InvalidServiceAction(T("OVH 未为这台服务器提供网页控制台。"))
        params = {"type": access, "ttl": 5}
        try:
            ip = ipaddress.ip_address(source_ip)
            if ip.version == 4 and ip.is_global:
                params["ipToAllow"] = str(ip)
        except ValueError:
            pass
        task = _write(c.post, path + "/access", **params) or {}
        task_id = task.get("taskId")
        if type(task_id) is not int or task_id <= 0:
            raise InvalidServiceAction(T("OVH 未返回可用的控制台任务。"))
        for _ in range(9):
            status = task.get("status")
            if status == "done":
                break
            if status in ("cancelled", "customerError", "ovhError"):
                raise InvalidServiceAction(T("OVH 未能开启网页控制台。"))
            time.sleep(1.5)
            task = A._get(c, f"{root}/task/{task_id}") or {}
        if task.get("status") != "done":
            raise InvalidServiceAction(T("OVH 正在准备控制台，请稍后到官方面板核对。"))
        value = (A._get(c, path + "/access", type=access) or {}).get("value")
    return _console_url(value)


def _console_url(value):
    if isinstance(value, str) and not any(ord(ch) < 32 or ch.isspace() or ch == "\\" for ch in value):
        try:
            url = urlsplit(value)
            host = url.hostname or ""
            if (url.scheme == "https" and url.port in (None, 443) and url.username is None and url.password is None
                    and any(host.endswith("." + domain) or host == domain for domain in CONSOLE_DOMAINS)):
                return value
        except ValueError:
            pass
    raise InvalidServiceAction(T("OVH 返回的控制台地址无法安全打开，请在官方面板进入控制台。"))


def _billing_price(service):
    billing = service.get("billing") or {}
    option = billing.get("pricing") or {}
    price = option.get("price") or {}
    currency = price.get("currencyCode") or ""
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        return None
    try:
        value = Decimal(str(price.get("value")))
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    return value, currency, option.get("duration") or "", option.get("interval")


def renewal_price(c, path, service):
    main = _billing_price(service)
    if main is None:
        return {}
    base, currency, duration, interval = main
    options, failure = OV._read(c, path + "/options")
    partial = bool(failure) or not isinstance(options, list)
    total = base
    for option in options or []:
        part = _billing_price(option) if isinstance(option, dict) else None
        if part is None or part[1:] != main[1:]:
            partial = True
        else:
            total += part[0]
    return {"total": f"{total:.2f} {currency}", "amount": float(total), "currency": currency,
            "duration": duration, "partial": partial,
            "cny": FX.cny(float(total), currency)}


def renewal_settings(c, name, kind, include_price=False):
    root = _vps_path(c, name) if kind == "vps" else A._owned_server_path(c, name)
    legacy = A._get(c, root + "/serviceInfos") or {}
    return renewal_from_info(c, legacy, include_price)


def renewal_from_info(c, legacy, include_price=False):
    """Read billing for a service whose ownership has already been checked."""
    service_id = legacy.get("serviceId")
    if type(service_id) is not int or service_id <= 0:
        return {"error": "unavailable"}
    path = f"/services/{service_id}"
    response, error = OV._read(c, path)
    if error:
        return {"error": error}
    billing = (response or {}).get("billing") or {}
    renew = billing.get("renew") or {}
    current = renew.get("current") or {}
    modes = (renew.get("capacities") or {}).get("mode") or []
    lifecycle = (billing.get("lifecycle") or {}).get("current") or {}
    termination = any(isinstance(action, str) and action.startswith("terminate") for action in lifecycle.get("pendingActions") or [])
    old = legacy.get("renew") or {}
    cancelling = old.get("deleteAtExpiration") is True or termination
    locked = old.get("forced") is True or cancelling
    mode, period = current.get("mode") or "", current.get("period") or ""
    price = renewal_price(c, path, response or {}) if include_price else {}
    return {"service_id": service_id, "mode": mode, "period": period, "price": price,
            "expiration": legacy.get("expiration"), "cancelling": cancelling,
            "modes": [x for x in RENEW_MODES if x in modes], "locked": locked,
            "editable": not locked and mode in RENEW_MODES and bool(re.fullmatch(r"P[1-9][0-9]*[MY]", period))}


def change_renewal(c, name, kind, original_mode, original_period, mode):
    settings = renewal_settings(c, name, kind)
    if not settings.get("editable") or mode not in settings.get("modes", []):
        raise InvalidServiceAction(T("OVH 当前未允许修改这台机器的续费方式。"))
    if (settings["mode"], settings["period"]) != (original_mode, original_period):
        raise InvalidServiceAction(T("续费方式或周期已改变，请刷新后重新确认。"))
    if mode != settings["mode"]:
        _write(c.put, f"/services/{settings['service_id']}", renew={"mode": mode, "period": settings["period"]})
