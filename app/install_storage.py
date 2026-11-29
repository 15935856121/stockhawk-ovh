"""Validate advanced OVH reinstall storage against the selected template and disk group."""
import re
from typing import Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from . import account as A
from . import ovh_views as OV
from .i18n import T

SOFT_LEVELS = {
    "btrfs": {0, 1, 5, 6, 10}, "ext4": {0, 1, 5, 6, 10}, "xfs": {0, 1, 5, 6, 10},
    "zfs": {0, 1, 5, 6, 7}, "swap": {1}, "ntfs": {1},
}
MAX_INPUT = 24000
HARD_MIN = {0: 1, 1: 2, 5: 3, 6: 4, 10: 4, 50: 6, 60: 8}


class InvalidStorage(ValueError):
    pass


class _StorageInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class VolumeName(_StorageInput):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


class Extras(_StorageInput):
    lv: VolumeName | None = None
    zp: VolumeName | None = None


class Partition(_StorageInput):
    fileSystem: str = Field(min_length=2, max_length=12)
    mountPoint: str = Field(min_length=1, max_length=128)
    size: int = Field(ge=0, le=2**53 - 1)
    raidLevel: Literal[0, 1, 5, 6, 7, 10] | None = None
    extras: Extras | None = None


class Partitioning(_StorageInput):
    schemeName: str | None = Field(default=None, min_length=1, max_length=128)
    disks: int | None = Field(default=None, ge=1, le=256)
    layout: list[Partition] = Field(default_factory=list, max_length=32)


class HardwareRaid(_StorageInput):
    disks: int | None = Field(default=None, ge=1, le=256)
    raidLevel: Literal[0, 1, 5, 6, 10, 50, 60]
    arrays: int = Field(default=1, ge=1, le=128)
    spares: int = Field(default=0, ge=0, le=128)


class StorageInput(_StorageInput):
    partitioning: Partitioning | None = None
    hardwareRaid: list[HardwareRaid] = Field(default_factory=list, max_length=16)


def _template_path(system):
    return f"/dedicated/installationTemplate/{quote(system, safe='')}"


def _raid_groups(profile):
    return {group["diskGroupId"] for controller in (profile or {}).get("controllers") or []
            for group in controller.get("disks") or [] if type(group.get("diskGroupId")) is int}


def _raid_supported(profile, group):
    ids = _raid_groups(profile)
    if ids:
        return group["diskGroupId"] in ids
    return bool((profile or {}).get("controllers") and group.get("raidController") not in (None, "", "none", "N/A"))


def view(c, name, system):
    root = A._owned_server_path(c, name)
    hw = A._get(c, root + "/specifications/hardware") or {}
    layout = A._install_disk_layout(hw)
    systems = A._debian_templates(A._get(c, root + "/install/compatibleTemplates") or {})
    system = system or ("debian12_64" if "debian12_64" in systems else next(iter(systems), ""))
    if system not in systems and system:
        raise A.InvalidInstallTemplate()
    profile, _ = OV._read(c, root + "/install/hardwareRaidProfile")
    template, template_error = OV._read(c, _template_path(system)) if system else ({}, "")
    schemes, scheme_error = OV._read(c, _template_path(system) + "/partitionScheme") if system else ([], "")
    return {"layout": layout, "systems": systems, "system": system, "template": template or {},
            "template_error": template_error, "schemes": schemes or [], "scheme_error": scheme_error,
            "raid_groups": sorted(group["diskGroupId"] for group in hw.get("diskGroups") or []
                                  if type(group.get("diskGroupId")) is int and _raid_supported(profile, group))}


def _validate_partitions(c, system, settings, max_disks):
    if settings.disks and max_disks and settings.disks > max_disks:
        raise InvalidStorage(T("参与分区的磁盘数超过所选盘组。"))
    if settings.schemeName and settings.layout:
        raise InvalidStorage(T("请选择预设分区方案或自定义分区。"))
    if settings.schemeName:
        if settings.schemeName not in (A._get(c, _template_path(system) + "/partitionScheme") or []):
            raise InvalidStorage(T("所选系统没有提供该分区方案。"))
        return
    if not settings.layout:
        raise InvalidStorage(T("请提供分区方案名称或分区列表。"))
    meta = A._get(c, _template_path(system)) or {}
    if meta.get("noPartitioning") is True or not meta.get("filesystems"):
        raise InvalidStorage(T("此系统模板没有提供可用的自定义分区。"))
    points = [partition.mountPoint for partition in settings.layout]
    root = meta.get("rootMountpoint") or "/"
    if root not in points or len(set(points)) != len(points) or sum(row.size == 0 for row in settings.layout) > 1:
        raise InvalidStorage(T("分区须包含唯一根挂载点，每个挂载点只能使用一次，并且最多一项占用剩余空间。"))
    for partition in settings.layout:
        fs, mount, level, extras = partition.fileSystem, partition.mountPoint, partition.raidLevel, partition.extras
        if fs not in meta["filesystems"] or not (mount == "swap" if fs == "swap" else re.fullmatch(r"/[^\s]*", mount)):
            raise InvalidStorage(T("文件系统或挂载点与所选模板不兼容。"))
        if (level is not None and level not in SOFT_LEVELS.get(fs, set())
                or meta.get("softRaidOnlyMirroring") and (level not in (0, 1, None) or (settings.disks or max_disks) > 2)):
            raise InvalidStorage(T("所选软 RAID 级别与系统模板或文件系统不兼容。"))
        if extras and ((extras.lv and (not meta.get("lvmReady") or fs not in ("btrfs", "ext4", "xfs")))
                       or (extras.zp and fs != "zfs")):
            raise InvalidStorage(T("LVM 或 ZFS 参数与所选文件系统不兼容。"))


def compile_options(c, root, system, hardware, disk_group, raw, scheme=""):
    try:
        if len(raw) > MAX_INPUT:
            raise ValueError
        storage = StorageInput.model_validate_json(raw) if raw else StorageInput()
        preset = Partitioning(schemeName=scheme) if scheme else None
    except ValueError:
        raise InvalidStorage(T("高级存储应为有效的 OVH 分区与 RAID JSON。")) from None
    if preset:
        if storage.partitioning:
            raise InvalidStorage(T("请选择预设分区方案或自定义分区。"))
        storage.partitioning = preset
    if not storage.partitioning and not storage.hardwareRaid:
        raise InvalidStorage(T("请填写分区或 RAID 配置。"))
    group = next(row for row in hardware["diskGroups"] if row.get("diskGroupId") == disk_group)
    max_disks = int(group.get("numberOfDisks") or 0)
    payload = {}
    if storage.hardwareRaid:
        profile = A._get(c, root + "/install/hardwareRaidProfile") or {}
        if not _raid_supported(profile, group):
            raise InvalidStorage(T("所选盘组未报告支持硬件 RAID。"))
        if max_disks:
            if len(storage.hardwareRaid) > 1 and any(row.disks is None for row in storage.hardwareRaid):
                raise InvalidStorage(T("配置多个硬件阵列时，请填写每个阵列的参与盘数量。"))
            allocated = 0
            for row in storage.hardwareRaid:
                disks = row.disks if row.disks is not None else max_disks - row.spares
                if disks < HARD_MIN[row.raidLevel]:
                    raise InvalidStorage(T("硬件 RAID 级别需要更多磁盘。"))
                allocated += disks + row.spares
            if allocated > max_disks:
                raise InvalidStorage(T("硬件 RAID 参与盘或热备盘数量超过所选盘组。"))
        payload["hardwareRaid"] = [row.model_dump(exclude_none=True) for row in storage.hardwareRaid]
    if storage.partitioning:
        _validate_partitions(c, system, storage.partitioning, max_disks)
        payload["partitioning"] = storage.partitioning.model_dump(exclude_none=True, exclude_defaults=True)
    return payload
