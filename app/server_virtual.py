"""Account-scoped virtual MAC and vRack membership for dedicated servers."""
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from . import account as A
from . import ovh_views as OV
from . import server_ip as SIP
from . import service_details as SD
from .i18n import T

MAC = "/virtualMac"
VRACK = "/vrack"
MAC_TYPES = ("ovh", "vmware")
ACTIONS = frozenset({"mac-create", "mac-link", "mac-unlink", "vrack-join", "vrack-leave"})


def _part(value):
    return quote(value, safe=":")


def _mac(c, root, address):
    path = root + MAC + "/" + _part(address)
    record, mac_error = OV._read(c, path)
    ips, ip_error = OV._read(c, path + "/virtualAddress")
    return {"mac": address, "type": (record or {}).get("type"), "error": mac_error, "ip_error": ip_error,
            "addresses": SIP._details(c, path + "/virtualAddress", ips or [])}


def _vrack_choices(c, name, options):
    def allowed(rack):
        row, error = OV._read(c, VRACK + "/" + _part(rack) + "/allowedServices")
        return rack if name in ((row or {}).get("dedicatedServer") or []) else None, error

    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        results = list(pool.map(allowed, options))
    return [rack for rack, _ in results if rack], next((error for _, error in results if error), "")


def network_settings(c, name):
    root = A._owned_server_path(c, name)
    network, _ = OV._read(c, root + "/specifications/network")
    supported = ((network or {}).get("vmac") or {}).get("supported")
    addresses, mac_error = OV._read(c, root + MAC) if supported is not False else (None, "")
    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        macs = list(pool.map(lambda mac: _mac(c, root, mac), addresses or []))
    joined, joined_error = OV._read(c, root + VRACK)
    racks, rack_error = OV._read(c, VRACK)
    eligible, eligibility_error = _vrack_choices(c, name, sorted(set(racks or []) - set(joined or []))) if not joined_error else ([], "")
    return {"macs": macs, "mac_error": mac_error, "mac_supported": supported,
            "joined_racks": joined or [], "joined_error": joined_error, "eligible_racks": eligible,
            "rack_error": rack_error or eligibility_error, "panels": SD.server_network_panels(c, root)}


def _change_vrack(c, root, name, action, rack):
    attached = A._get(c, root + VRACK) or []
    if action == "vrack-leave":
        if rack not in attached:
            raise SD.InvalidServiceAction(T("此 vRack 不再关联该服务器，请刷新页面。"))
        return SD._write(c.delete, root + VRACK + "/" + _part(rack))
    if rack in attached or rack not in (A._get(c, VRACK) or []):
        raise SD.InvalidServiceAction(T("请选择此账户中可加入的 vRack。"))
    path = VRACK + "/" + _part(rack)
    allowed = A._get(c, path + "/allowedServices") or {}
    if name not in (allowed.get("dedicatedServer") or []):
        raise SD.InvalidServiceAction(T("OVH 当前不允许该服务器加入所选 vRack。"))
    return SD._write(c.post, path + "/dedicatedServer", dedicatedServer=name)


def change_network(c, name, action, *, address="", mac="", rack="", machine="", kind=""):
    root = A._owned_server_path(c, name)
    if action in ("vrack-join", "vrack-leave"):
        return _change_vrack(c, root, name, action, rack)
    spec = A._get(c, root + "/specifications/network") or {}
    if (spec.get("vmac") or {}).get("supported") is False:
        raise SD.InvalidServiceAction(T("此服务器不支持虚拟 MAC。"))
    path = root + MAC
    ip = SIP._address(address)
    if ip is None or ip.version != 4:
        raise SD.InvalidServiceAction(T("虚拟 MAC 需要该服务器分配的额外 IPv4。"))
    if action != "mac-create":
        if mac not in (A._get(c, path) or []):
            raise SD.InvalidServiceAction(T("所选 MAC 地址不属于当前服务器。"))
        path += "/" + _part(mac) + "/virtualAddress"
    if action == "mac-unlink":
        if str(ip) not in (A._get(c, path) or []):
            raise SD.InvalidServiceAction(T("此 IP 与 MAC 的关联已变化，请刷新页面。"))
        return SD._write(c.delete, path + "/" + str(ip))
    ip, block = SIP._owned_block(c, root, address)
    allocation = A._get(c, SIP._ip_path(block, "")) or {}
    routed_to = (allocation.get("routedTo") or {}).get("serviceName")
    if allocation.get("type") != "failover" or (routed_to and routed_to != name):
        raise SD.InvalidServiceAction(T("虚拟 MAC 需要该服务器分配的额外 IPv4。"))
    machine = machine.strip()
    if not machine or len(machine) > 128:
        raise SD.InvalidServiceAction(T("请输入虚拟机名称。"))
    data = {"ipAddress": str(ip), "virtualMachineName": machine}
    if action == "mac-create":
        if kind not in MAC_TYPES:
            raise SD.InvalidServiceAction(T("请选择虚拟 MAC 类型。"))
        data["type"] = kind
    return SD._write(c.post, path, **data)
