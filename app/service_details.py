"""Account-scoped OVH service inspection and explicit VPS power actions."""
from urllib.parse import quote

from . import account as A
from . import ovh_views as OV
from .i18n import T, TDict

SERVER_SECTIONS = TDict({"maintenance": "维护与安装", "network": "网络与防护", "options": "备份与服务选项"})
VPS_ACTIONS = TDict({"start": "开机", "stop": "关机", "reboot": "重启服务器", "createSnapshot": "创建 VPS 快照"})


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
            _details(c, root, "/plannedIntervention", T("计划维护"),
                     [("type", T("类型")), ("status", T("状态")), ("wantedStartDate", T("计划开始")), ("expectedEndDate", T("预计结束"))]),
            _details(c, root, "/intervention", T("维护记录"), [("type", T("类型")), ("date", T("时间"))]),
            _installation(c, root),
            _bios(c, root),
        ]
    if section == "network":
        return [
            _object(c, root, "/features/firewall", T("防火墙"),
                    [("enabled", T("已启用")), ("mode", T("模式")), ("model", T("型号"))]),
            _object(c, root, "/burst", T("突发带宽"), [("status", T("状态")), ("capacity", T("带宽"))]),
            _values(c, root, "/vrack", "vRack", T("服务名")),
            _details(c, root, "/virtualMac", T("虚拟 MAC"), [("macAddress", "MAC"), ("type", T("类型"))]),
            _values(c, root, "/virtualNetworkInterface", T("虚拟网卡"), T("编号")),
            _values(c, root, "/secondaryDnsDomains", T("辅助 DNS"), T("域名")),
        ]
    return [
        _object(c, root, "/features/backupFTP", T("FTP 备份"),
                [("ftpBackupName", T("主机名")), ("quota", T("容量")), ("usage", T("已用容量")), ("type", T("类型"))]),
        _values(c, root, "/features/backupFTP/access", T("FTP 访问范围"), "IP"),
        _details(c, root, "/option", T("服务附加选项"), [("option", T("名称")), ("state", T("状态"))]),
    ]


def _installation(c, root):
    status, error = OV._read(c, root + "/install/status")
    fields = [("comment", T("阶段")), ("status", T("状态")), ("error", T("错误"))]
    rows = [_fields(step, fields) for step in (status or {}).get("progress") or [] if isinstance(step, dict)]
    return _heading(T("重装进度"), list(filter(None, rows)), error)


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
        _object(c, root, "/distribution", T("操作系统"), [("name", T("名称")), ("distribution", T("发行版"))]),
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
