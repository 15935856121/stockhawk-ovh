"""IP and DNS settings for an owned dedicated server."""
import ipaddress
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from . import account as A
from . import ovh_views as OV
from . import service_details as SD
from .i18n import T

PROTECTION = {"reverse": "/reverse", "mitigation": "/mitigation"}
SECONDARY = "/secondaryDnsDomains"
ACTIONS = frozenset({"reverse-save", "reverse-delete", "mitigation-on", "mitigation-off", "dns-add", "dns-delete"})


def _network(block):
    try:
        return ipaddress.ip_network(block, strict=False)
    except ValueError:
        return None


def _address(raw):
    try:
        return ipaddress.ip_address(raw) if isinstance(raw, str) and "%" not in raw else None
    except ValueError:
        return None


def _ip_path(block, suffix):
    return "/ip/" + quote(block, safe=":") + suffix


def _details(c, path, keys):
    rows = []
    for key in keys:
        detail, error = OV._read(c, path + "/" + quote(key, safe=":"))
        rows.append({"key": key, "detail": detail if isinstance(detail, dict) else {}, "error": error or (
            "" if isinstance(detail, dict) else "error")})
    return rows


def _block_status(c, block):
    network = _network(block)
    if network is None:
        return None
    view = {"block": block, "version": network.version}
    for key, suffix in PROTECTION.items():
        if key == "mitigation" and network.version != 4:
            continue
        path = _ip_path(block, suffix)
        records, error = OV._read(c, path)
        keys = [record for record in (records or [])
                if (address := _address(record)) is not None and address in network]
        view[key] = {"error": error, "rows": _details(c, path, keys)}
    return view


def ip_settings(c, name):
    root = A._owned_server_path(c, name)
    blocks, ip_error = OV._read(c, root + "/ips")
    domains, dns_error = OV._read(c, root + SECONDARY)
    domain_rows = _details(c, root + SECONDARY, domains or [])
    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        block_rows = list(filter(None, pool.map(lambda block: _block_status(c, block), blocks or [])))
    return {"ip_blocks": block_rows, "ip_error": ip_error, "domains": domain_rows, "dns_error": dns_error}


def _owned_block(c, root, raw):
    address = _address(raw)
    if address is None:
        raise SD.InvalidServiceAction(T("请输入这台独服分配到的 IP 地址。"))
    blocks = A._get(c, root + "/ips") or []
    matches = [(network.prefixlen, block) for block in blocks
               if (network := _network(block)) is not None and address in network]
    if not matches:
        raise SD.InvalidServiceAction(T("请输入这台独服分配到的 IP 地址。"))
    return address, max(matches)[1]


def change_ip_settings(c, name, action, address="", hostname=""):
    root = A._owned_server_path(c, name)
    if action == "dns-add":
        return SD._write(c.post, root + SECONDARY, domain=SD._hostname(hostname))
    if action == "dns-delete":
        domain = SD._hostname(hostname)
        domains = A._get(c, root + SECONDARY) or []
        if domain not in domains:
            raise SD.InvalidServiceAction(T("辅助 DNS 记录已变化，请刷新页面。"))
        return SD._write(c.delete, root + SECONDARY + "/" + quote(domain, safe=""))

    addr, block = _owned_block(c, root, address)
    if action == "reverse-save":
        return SD._write(c.post, _ip_path(block, "/reverse"), ipReverse=str(addr), reverse=SD._hostname(hostname))
    if action == "reverse-delete":
        return SD._write(c.delete, _ip_path(block, "/reverse/" + str(addr)))
    if action not in ("mitigation-on", "mitigation-off"):
        raise ValueError(action)
    if addr.version != 4:
        raise SD.InvalidServiceAction(T("OVH 永久 DDoS 缓解只支持 IPv4。"))
    path = _ip_path(block, "/mitigation")
    active = A._get(c, path) or []
    current = next((ip for ip in active if _address(ip) == addr), None)
    state = (A._get(c, path + "/" + quote(current, safe=":")) or {}) if current else {}
    if action == "mitigation-on" and not state.get("permanent"):
        return SD._write(c.post, path, ipOnMitigation=str(addr))
    if action == "mitigation-off" and state.get("permanent"):
        return SD._write(c.delete, path + "/" + quote(current, safe=":"))
