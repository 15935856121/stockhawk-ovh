"""Purchased specifications, OVH hardware records, and owner-imported measurements."""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import json
import math
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, IPvAnyAddress, ValidationError
from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.sqlite import insert

from . import account as A
from . import ovh_engine as E
from . import specs as S
from .i18n import T, TDict
from .models import AppSetting, HwMeasurement, Order

RESULTS = TDict({"unknown": "待核对", "partial": "已核对部分配置", "same": "与订购规格一致",
                 "upgrade": "实测升级", "reported_upgrade": "OVH 记录显示升级",
                 "down": "配置低于订购规格", "different": "配置有差异"})
FIELDS = TDict({"cpu": "CPU", "ram": "内存", "disk": "物理盘"})
ROW_STATES = TDict({"unknown": "待核对", "same": "一致", "upgrade": "升级", "down": "低于订购规格", "different": "有差异"})
STORAGE_SUFFIX = re.compile(r"(\d+)x(\d+)(nvme|ssd|sas|sata|sa|hdd)(?=[-_.]|$)", re.I)
STORAGE_START = re.compile(r"^(?:hybridsoftraid|softraid|hardraid|noraid)-", re.I)
RAM_OPTION = re.compile(r"^ram-(\d+)g(?:-|$)", re.I)
CPU_MODEL = re.compile(r"\b(?:xeon|epyc|ryzen|core\s+i[3579])\b", re.I)
DiskRank = {"nvme": 3, "ssd": 2, "sas": 0, "sata": 0, "sa": 0, "hdd": 0}
MeasureInt = Annotated[int, Field(strict=True, gt=0, le=10**16)]
Rate = Annotated[FiniteFloat, Field(ge=0, le=1_000_000)]
BILLING_TTL = 3600


class BadMeasurement(ValueError):
    pass


class DiskSample(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Annotated[str, Field(pattern=r"^(nvme|ssd|hdd)$")]
    bytes: MeasureInt


class CPUSample(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Annotated[str, Field(min_length=1, max_length=180)]
    cores: MeasureInt | None = None
    threads: MeasureInt | None = None


class Measurement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    captured_at: AwareDatetime
    addresses: Annotated[list[IPvAnyAddress], Field(min_length=1, max_length=64)]
    cpu: CPUSample | None = None
    ram_bytes: MeasureInt | None = None
    disks: Annotated[list[DiskSample], Field(max_length=64)] = Field(default_factory=list)
    link_mbps: Rate | None = None
    upload_mbps: Rate | None = None
    download_mbps: Rate | None = None
    test_peer: Annotated[str, Field(max_length=120)] = ""


def _json_object(raw):
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def _spec(cpu=None, ram=None, disks=None):
    return {"cpu": cpu or {}, "ramGb": ram, "disks": disks or []}


def _billing_option_codes(option):
    resource = (option.get("resource") or {}).get("product") or {}
    plan = (option.get("billing") or {}).get("plan") or {}
    return [(code or "").strip() for code in (resource.get("name"), plan.get("code"))]


def parse_purchased_spec(service, options):
    product = (service.get("resource") or {}).get("product") or {}
    plan = (service.get("billing") or {}).get("plan") or {}
    description = (product.get("description") or "").strip()
    cpu = {"model": description} if CPU_MODEL.search(description) and len(description) <= 180 and "\n" not in description else {}
    ram_candidates, disk_candidates = set(), set()
    for option in options:
        if not isinstance(option, dict):
            continue
        for code in _billing_option_codes(option):
            if amount := RAM_OPTION.match(code):
                ram_candidates.add(int(amount[1]))
                break
            if STORAGE_START.match(code):
                disks = tuple(sorted((int(n), int(gb), DiskRank[kind.lower()]) for n, gb, kind in STORAGE_SUFFIX.findall(code)))
                if disks:
                    disk_candidates.add(disks)
                    break
    ram = next(iter(ram_candidates)) if len(ram_candidates) == 1 else None
    disks = [{"n": n, "gb": gb, "rank": rank} for n, gb, rank in next(iter(disk_candidates))] if len(disk_candidates) == 1 else []
    spec = _spec(cpu, ram, disks)
    return {**spec, "plan": plan.get("invoiceName") or plan.get("code") or "", "source": "billing" if has_hardware(spec) else ""}


def purchased_spec(c, server, order=None):
    if order:
        snapshot = _json_object(order.spec_json)
        original = snapshot.get("official") or {}
        if (snapshot.get("server") == server["name"] and snapshot.get("linkedBy") in ("订单明细", "Order details")
                and not original.get("note") and has_hardware(original)):
            return {**original, "plan": order.plan_code, "source": "order"}
    service_id = server.get("serviceId")
    if type(service_id) is int and service_id > 0:
        path = f"/services/{service_id}"
        service = A._soft(c, path, {}) or {}
        options = A._soft(c, path + "/options", []) or []
        return parse_purchased_spec(service, options)
    return {**_spec(), "plan": "", "source": ""}


def _billing_key(server):
    return server["name"], server.get("serviceId"), server.get("ip")


def billing_inventory(endpoint, creds, servers, cached):
    """Refresh subscription specifications after the core inventory is visible."""
    now = time.time()
    existing, pending = {}, []
    for server in servers:
        if not server.get("serviceId") or not has_hardware(server.get("hardware") or {}):
            continue
        key = _billing_key(server)
        hit = cached.get(key)
        if hit and now - hit["at"] < (BILLING_TTL if hit["spec"]["source"] else A.CACHE_TTL):
            existing[key] = hit
        else:
            pending.append(server)
    if pending:
        client = E.make_client(endpoint, *creds, timeout=(4, 10))
        with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
            for server, spec in zip(pending, pool.map(lambda srv: purchased_spec(client, srv), pending)):
                existing[_billing_key(server)] = {"at": time.time(), "spec": spec}
    return existing


def has_hardware(spec):
    return bool((spec.get("cpu") or {}).get("model") or spec.get("ramGb") or spec.get("disks"))


def _disk_units(disks):
    units = []
    for disk in disks or []:
        n, gb, rank = disk.get("n"), disk.get("gb"), disk.get("rank")
        if type(n) is not int or not 1 <= n <= 64 or not isinstance(gb, (int, float)) or not math.isfinite(gb) or gb <= 0:
            return []
        units.extend([(rank if rank in (2, 3) else 0, gb)] * n)
        if len(units) > 64:
            return []
    return units


def _covers(candidate, expected):
    """One distinct drive must meet each expected medium and capacity."""
    matched = {}

    def assign(index, visited):
        rank, gb = expected[index]
        for i, (actual_rank, actual_gb) in enumerate(candidate):
            if i in visited or actual_rank < rank or actual_gb < 0.95 * gb:
                continue
            visited.add(i)
            if i not in matched or assign(matched[i], visited):
                matched[i] = index
                return True
        return False

    return all(assign(i, set()) for i in range(len(expected)))


def _disk_result(ordered, observed):
    expected, actual = _disk_units(ordered), _disk_units(observed)
    if not expected or not actual:
        return "unknown"
    above, below = _covers(actual, expected), _covers(expected, actual)
    return {(True, True): "same", (True, False): "upgrade", (False, True): "down"}.get((above, below), "different")


def _cpu_result(ordered, observed):
    def model(cpu):
        value = re.sub(r"\b\d+[- ]core\b", "", cpu.get("model") or "", flags=re.I)
        return re.sub(r"intel|amd|xeon|epyc|ryzen|core", "", S._norm(value))

    expected, actual = model(ordered), model(observed)
    if not expected or not actual:
        return "unknown"
    if expected != actual:
        return "different"
    before, after = ordered.get("cores"), observed.get("cores")
    if before and after and before != after:
        return "upgrade" if after > before else "down"
    return "same"


def compare(ordered, observed, measured=False):
    ordered, observed = ordered or {}, observed or {}
    o_cpu, a_cpu = ordered.get("cpu") or {}, observed.get("cpu") or {}
    o_ram, a_ram = ordered.get("ramGb"), observed.get("ramGb")
    o_disk, a_disk = ordered.get("disks") or [], observed.get("disks") or []
    ram_result = "unknown"
    if o_ram and a_ram:
        ram_result = "upgrade" if a_ram > o_ram + 1 else ("down" if a_ram < o_ram - 1 else "same")
    states = {"cpu": _cpu_result(o_cpu, a_cpu), "ram": ram_result, "disk": _disk_result(o_disk, a_disk)}
    values = set(states.values())
    if values == {"unknown"}:
        result = "unknown"
    elif "different" in values or {"upgrade", "down"} <= values:
        result = "different"
    elif "down" in values:
        result = "down"
    elif "upgrade" in values:
        result = "upgrade" if measured else "reported_upgrade"
    elif "unknown" in values:
        result = "partial"
    else:
        result = "same"
    return result, states


def format_field(spec, field):
    if not spec:
        return "–"
    if field == "ram":
        return f"{spec['ramGb']:g} GB" if spec.get("ramGb") else "–"
    if field == "disk":
        return S._disk_text(spec["disks"]) if spec.get("disks") else "–"
    cpu = spec.get("cpu") or {}
    text = cpu.get("model") or "–"
    if cpu.get("cores"):
        text += f" · {cpu['cores']}C"
        if cpu.get("threads"):
            text += f"/{cpu['threads']}T"
    return text


def network_rows(server, measurement):
    rows = []
    for label, registered_key, measured_key in ((T("上行"), "bandwidthOut", "upload_mbps"),
                                                 (T("下行"), "bandwidthIn", "download_mbps")):
        registered, measured = server.get(registered_key) or "", measurement.get(measured_key)
        parsed = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([GMK]?)bps", registered, re.I)
        above = False
        if parsed and measured is not None:
            multiplier = {"G": 1000, "M": 1, "K": 0.001, "": 0.000001}[parsed[2].upper()]
            above = measured > float(parsed[1]) * multiplier
        rows.append({"label": label, "registered": registered, "measured": measured, "above": above})
    return rows


def measurement_from_text(raw, server_ip, network=None):
    if len(raw) > 24_000:
        raise BadMeasurement(T("实测记录过长。"))
    try:
        sample = Measurement.model_validate_json(raw)
        if network:
            sample = Measurement.model_validate({**sample.model_dump(), **network})
    except ValidationError:
        raise BadMeasurement(T("请粘贴采集脚本生成的完整 JSON。")) from None
    try:
        expected = ipaddress.ip_address(server_ip)
    except ValueError:
        expected = None
    if expected not in sample.addresses:
        raise BadMeasurement(T("实测记录的 IP 与当前服务器不匹配。"))
    if sample.captured_at > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5):
        raise BadMeasurement(T("实测时间晚于当前时间，请核对服务器时钟。"))
    if not (sample.cpu or sample.ram_bytes or sample.disks or sample.link_mbps or sample.upload_mbps or sample.download_mbps):
        raise BadMeasurement(T("实测记录里没有可比较的硬件或网络数据。"))
    counts = Counter((round(disk.bytes / 10**9, 3), DiskRank[disk.kind]) for disk in sample.disks)
    disks = [{"n": count, "gb": gb, "rank": rank} for (gb, rank), count in sorted(counts.items(), reverse=True)]
    hardware = _spec(sample.cpu.model_dump() if sample.cpu else None,
                     round(sample.ram_bytes / 1024**3, 2) if sample.ram_bytes else None, disks)
    return {"captured_at": sample.captured_at.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
            "ip": server_ip, "hardware": hardware, "link_mbps": sample.link_mbps,
            "upload_mbps": sample.upload_mbps, "download_mbps": sample.download_mbps, "test_peer": sample.test_peer}


def measurement_key(user_id, endpoint, name):
    return "hw:" + hashlib.sha256(f"{user_id}:{endpoint}:{name}".encode()).hexdigest()[:60]


MEASUREMENT_SCOPE = ["user_id", "endpoint", "service_name"]


def _captured(value):
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        return parsed.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return parsed


def _measurement_rows(db, user_id, endpoint, names):
    """Fetch and backfill measurements without changing the public JSON representation."""
    names = set(names)
    if not names:
        return {}
    scope = (HwMeasurement.user_id == user_id, HwMeasurement.endpoint == endpoint)
    rows = db.scalars(select(HwMeasurement).where(*scope, HwMeasurement.service_name.in_(names)))
    measurements = {row.service_name: _json_object(row.payload_json) for row in rows}
    wanted = {measurement_key(user_id, endpoint, name): name for name in names - measurements.keys()}
    if not wanted:
        return measurements
    for entry in list(db.scalars(select(AppSetting).where(AppSetting.key.in_(wanted)))):
        name = wanted[entry.key]
        record = _json_object(entry.value)
        try:
            captured = _captured(record["captured_at"])
            ip = record["ip"]
            if not isinstance(ip, str) or not isinstance(record.get("result", "unknown"), str):
                raise ValueError("Invalid legacy measurement")
        except (ValueError, KeyError, TypeError):
            measurements[name] = record
            continue
        result = db.execute(insert(HwMeasurement).values(
            user_id=user_id, endpoint=endpoint, service_name=name, server_ip=ip,
            result=record.get("result", "unknown"), payload_json=entry.value, captured_at=captured
        ).on_conflict_do_nothing(index_elements=MEASUREMENT_SCOPE))
        if not result.rowcount:
            record = _json_object(db.scalar(select(HwMeasurement.payload_json)
                                           .where(*scope, HwMeasurement.service_name == name)))
        measurements[name] = record
        db.delete(entry)
    return measurements


def read_measurement(db, user_id, endpoint, name, ip=None):
    record = _measurement_rows(db, user_id, endpoint, [name]).get(name, {})
    return record if ip is None or record.get("ip") == ip else {}


def comparison_summary(ordered, observed, measured=False):
    result, states = compare(ordered, observed, measured)
    return {"result": result, "label": RESULTS[result],
            "upgrades": [FIELDS[field] for field, state in states.items() if state == "upgrade"]}


def field_gain(ordered, observed, field, state):
    if state != "upgrade":
        return ""
    if field == "ram":
        return f"+{(observed['ramGb'] / ordered['ramGb'] - 1) * 100:g}%"
    if field == "cpu":
        return f"+{observed['cpu']['cores'] - ordered['cpu']['cores']}C"
    expected, actual = _disk_units(ordered["disks"]), _disk_units(observed["disks"])
    before, after = sum(gb for _, gb in expected), sum(gb for _, gb in actual)
    if after > before * 1.05:
        return f"+{(after / before - 1) * 100:.0f}%"
    if min(rank for rank, _ in actual) > min(rank for rank, _ in expected):
        return T("介质升级")
    return ""


def comparison_summaries(db, user_id, endpoint, rows, billing=None):
    owned = {row["name"]: row for row in rows if row.get("ip")}
    summaries = {}
    for name, record in _measurement_rows(db, user_id, endpoint, owned).items():
        if record.get("ip") != owned[name]["ip"]:
            continue
        result = record.get("result", "unknown")
        states = record.get("states") or {}
        summaries[name] = {"result": result, "label": RESULTS.get(result, RESULTS["unknown"]),
                           "upgrades": [FIELDS[field] for field in FIELDS if states.get(field) == "upgrade"]}
    remaining = {name: row for name, row in owned.items() if name not in summaries}
    if not remaining:
        return summaries
    orders = db.scalars(select(Order).where(Order.user_id == user_id, Order.endpoint == endpoint, Order.kind == "order",
                                            Order.ovh_status == "delivered", Order.server_name.in_(remaining)).order_by(Order.id.desc()))
    for order in orders:
        if order.server_name in summaries:
            continue
        record = _json_object(order.spec_json)
        original = record.get("official") or {}
        row = remaining[order.server_name]
        if (record.get("ip") == row["ip"] and record.get("linkedBy") in ("订单明细", "Order details")
                and not original.get("note")):
            current = row.get("hardware") or {}
            report = comparison_summary(original, current if has_hardware(current) else record.get("actual"))
            if report["result"] != "unknown":
                summaries[order.server_name] = report
    for name, row in remaining.items():
        if name not in summaries and (hit := (billing or {}).get(_billing_key(row))):
            report = comparison_summary(hit["spec"], row.get("hardware"))
            if report["result"] != "unknown":
                summaries[name] = report
    return summaries


def save_measurement(db, user_id, endpoint, name, sample, baseline):
    _measurement_rows(db, user_id, endpoint, [name])
    result, states = compare(baseline, sample["hardware"], measured=True)
    record = json.dumps({**sample, "result": result, "states": states}, ensure_ascii=False)
    statement = insert(HwMeasurement).values(
        user_id=user_id, endpoint=endpoint, service_name=name, server_ip=sample["ip"], result=result,
        payload_json=record, captured_at=_captured(sample["captured_at"]),
    )
    saved = db.execute(statement.on_conflict_do_update(index_elements=MEASUREMENT_SCOPE, set_={
        "server_ip": statement.excluded.server_ip, "result": statement.excluded.result,
        "payload_json": statement.excluded.payload_json, "captured_at": statement.excluded.captured_at,
    }, where=or_(HwMeasurement.server_ip != statement.excluded.server_ip,
                 HwMeasurement.captured_at <= statement.excluded.captured_at)))
    if not saved.rowcount:
        raise BadMeasurement(T("当前服务器已有更新的实测记录。"))
    db.execute(delete(AppSetting).where(AppSetting.key == measurement_key(user_id, endpoint, name)))
    db.commit()
