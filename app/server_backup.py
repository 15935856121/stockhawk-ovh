"""Backup storage and access rules scoped to one owned dedicated server."""
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from ovh.exceptions import ResourceNotFoundError

from . import account as A
from . import ovh_views as OV
from . import service_details as SD
from .i18n import T

FTP = "/features/backupFTP"
PROTOCOLS = ("ftp", "nfs", "cifs")
ACTIONS = frozenset({"activate", "password", "add-access", "update-access", "remove-access", "delete-storage"})


def _acl(c, path, block):
    detail, error = OV._read(c, path + "/access/" + quote(block, safe=""))
    if not isinstance(detail, dict):
        return {"block": block, "detail": {}, "error": error or "error"}
    return {"block": block, "detail": detail, "error": error}


def backup_settings(c, name, endpoint):
    root = A._owned_server_path(c, name)
    path = root + FTP
    ftp_supported = endpoint != "ovh-us"
    ftp, ftp_error = OV._read(c, path) if ftp_supported else (None, "")
    cloud, cloud_error = OV._read(c, root + "/features/backupCloud")
    access = []
    eligible = []
    access_error = eligible_error = ""
    if isinstance(ftp, dict) and ftp.get("ftpBackupName"):
        blocks, access_error = OV._read(c, path + "/access")
        allowed, eligible_error = OV._read(c, path + "/authorizableBlocks")
        eligible = sorted(set(allowed or []) - set(blocks or [])) if not access_error else []
        with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
            access = list(pool.map(lambda block: _acl(c, path, block), blocks or []))
    return {"ftp": ftp or {}, "ftp_error": ftp_error, "ftp_supported": ftp_supported, "access": access,
            "access_error": access_error, "eligible": eligible, "eligible_error": eligible_error,
            "cloud": cloud or {}, "cloud_error": cloud_error, "panels": SD.server_options(c, root)}


def change_backup(c, name, endpoint, action, block="", protocols=()):
    path = A._owned_server_path(c, name) + FTP
    if endpoint == "ovh-us":
        raise SD.InvalidServiceAction(T("当前区域未提供 FTP 备份。"))
    try:
        state = A._get(c, path) or {}
    except ResourceNotFoundError:
        if action != "activate":
            raise SD.InvalidServiceAction(T("此服务器的备份空间尚未启用。")) from None
        return SD._write(c.post, path)
    if action == "activate":
        return
    if not state.get("ftpBackupName"):
        raise SD.InvalidServiceAction(T("此服务器的备份空间尚未启用。"))
    if action == "password":
        return SD._write(c.post, path + "/password")
    if action == "delete-storage":
        return SD._write(c.delete, path)

    access_path = path + "/access"
    active = A._get(c, access_path) or []
    detail_path = access_path + "/" + quote(block, safe="")
    if action == "remove-access":
        if block in active:
            return SD._write(c.delete, detail_path)
        return
    if not protocols or not set(protocols).issubset(PROTOCOLS):
        raise SD.InvalidServiceAction(T("请至少选择一种备份访问协议。"))
    values = {protocol: protocol in protocols for protocol in PROTOCOLS}
    if action == "update-access" and block in active:
        return SD._write(c.put, detail_path, **values)
    if action == "add-access" and block not in active and block in (A._get(c, path + "/authorizableBlocks") or []):
        return SD._write(c.post, access_path, ipBlock=block, **values)
    raise SD.InvalidServiceAction(T("此地址段的备份授权选项已变化，请刷新页面。"))
