"""Opt-in, read-only checks for owned dedicated servers and VPS subscriptions."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import datetime as dt
import json
import logging
import secrets
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import select

from . import account as A
from . import fleet as FL
from . import ovh_engine as E
from . import server_aliases as SA
from . import service_details as SD
from .config import APP_TZ, PANEL_ORIGIN
from .db import SessionLocal
from .i18n import T, lang_scope, norm
from .models import AppSetting, Credential, NotifySetting, User
from .notify import send
from .telegram_message import TelegramCard
from .worker import load_creds

PERIOD = 1800
PREF = "service_watch:"
TZ = ZoneInfo(APP_TZ)
log = logging.getLogger("service-watch")


@dataclass(frozen=True)
class Alert:
    event: str
    title: str
    detail: str
    tier: int | None = None


def _object(row):
    try:
        value = json.loads(row.value) if row else {}
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def settings(db, user_id):
    return _object(db.get(AppSetting, PREF + str(user_id)))


def _put(db, key, value):
    row = db.get(AppSetting, key)
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if row:
        row.value = encoded
    else:
        db.add(AppSetting(key=key, value=encoded))


def save_settings(db, user_id, due, health):
    before = settings(db, user_id)
    prefs = {"due": due, "health": health}
    for kind, enabled in (("due", due), ("health", health)):
        key = kind + "_generation"
        prefs[key] = (before.get(key) if before.get(kind) == enabled else None) or secrets.token_hex(8)
    _put(db, PREF + str(user_id), prefs)


def days_left(expiration, today):
    try:
        return (dt.date.fromisoformat((expiration or "")[:10]) - today).days
    except (ValueError, TypeError):
        return None


def observe(previous, service, today, prefs):
    """Return only new alert transitions. Missing provider values do not overwrite past observations."""
    state = dict(previous)
    alerts = []
    expiration = service.get("expiration")
    left = days_left(expiration, today)
    if prefs.get("due") and (service.get("mode") == "manual" or service.get("cancelling")) and left is not None:
        due = previous.get("due") or {}
        same_cycle = due.get("expiration") == expiration
        reached = next((tier for tier in (1, 3, 7, 14) if 0 <= left <= tier), None)
        notified = set(due.get("tiers") or ()) if same_cycle else set()
        if reached is not None and reached not in notified:
            notified.add(reached)
            if previous.get("due") is not None or reached <= 7:
                urgent = reached == 1
                alerts.append(Alert("SERVICE_DUE_URGENT" if urgent else "SERVICE_DUE_WARN",
                                    T("服务器即将到期"), T("剩余 {0} 天", left), reached))
        state["due"] = {"expiration": expiration, "tiers": sorted(notified)}
    elif prefs.get("due") and left is not None and service.get("mode") == "automatic":
        state.setdefault("due", {"expiration": expiration, "tiers": []})
    if prefs.get("health"):
        status = service.get("state")
        if status:
            bad = status != "ok" if service["kind"] == "dedicated" else status in ("stopped", "stopping", "maintenance")
            prior = previous.get("bad")
            if prior is not None and bad != prior:
                alerts.append(Alert("SERVICE_HEALTH_CRIT" if bad else "SERVICE_RECOVERED",
                                    T("服务器状态异常") if bad else T("服务器已恢复正常"), status))
            state["bad"] = bad
        cycle = service.get("trafficCycle")
        if service.get("throttled") is True and cycle and state.get("throttle") != cycle:
            if previous.get("traffic_seen"):
                alerts.append(Alert("SERVICE_THROTTLED", T("服务器公网带宽已限速"), T("配额重置日期：{0}", cycle)))
            state["throttle"] = cycle
        if service.get("throttled") is not None:
            state["traffic_seen"] = True
        issues = service.get("maintenance")
        if issues is not None:
            past_seen = previous.get("maintenance")
            if past_seen is not None:
                for issue in sorted(set(issues) - set(past_seen)):
                    alerts.append(Alert("SERVICE_MAINTENANCE", T("新增机房计划维护"), T("维护单 #{0}", issue)))
            state["maintenance"] = list(dict.fromkeys([*(past_seen or []), *issues]))[-100:]
    return state, alerts


def _maintenance(client, root):
    path = root + "/plannedIntervention"
    ids = A._soft(client, path)
    if not isinstance(ids, list):
        return None
    active = []
    for ident in ids:
        if type(ident) is not int:
            continue
        detail = A._soft(client, f"{path}/{ident}")
        if not isinstance(detail, dict):
            return None
        if detail.get("status") in ("doing", "todo"):
            active.append(str(ident))
    return active


def _inspect(client, endpoint, kind, name, prefs, today):
    root = ("/dedicated/server/" if kind == "dedicated" else "/vps/") + quote(name, safe="")
    info = A._soft(client, root) or {}
    legacy = (A._soft(client, root + "/serviceInfos") or {}) if prefs["due"] else {}
    expiry = legacy.get("expiration")
    left = days_left(expiry, today)
    renewal = SD.renewal_from_info(client, legacy, include_price=True) if left is not None and 0 <= left <= 14 else {}
    service = FL.asset(endpoint, kind, {"name": name, "state": info.get("state"), "expiration": expiry,
                                      "daysLeft": left, "serviceInfo": legacy}, renewal)
    if kind == "dedicated" and prefs["health"]:
        network = A._soft(client, root + "/specifications/network") or {}
        traffic = network.get("traffic") or {}
        service.update(throttled=traffic.get("isThrottled"), trafficCycle=traffic.get("resetQuotaDate") or expiry,
                       maintenance=_maintenance(client, root))
    return service


def _scopes():
    with SessionLocal() as db:
        users = db.scalars(select(User).join(NotifySetting, NotifySetting.user_id == User.id)
                           .where(User.is_active.is_(True)))
        scopes = []
        for user in users:
            prefs = settings(db, user.id)
            notice = db.get(NotifySetting, user.id)
            if not (prefs.get("due") or prefs.get("health")) or not (
                notice.webhook_url_enc or notice.telegram_token_enc and notice.telegram_chat_id
            ):
                continue
            for credential in FL.verified_credentials(db, user.id):
                if keys := load_creds(user.id, credential.endpoint):
                    scopes.append((user.id, credential.id, credential.endpoint, credential.updated_at,
                                   keys, prefs, norm(notice.lang or user.lang)))
        return scopes


def _notify(user_id, endpoint, service, alias, alert):
    label = alias or service["name"]
    path = service["url"] + ("/renewal" if alert.tier is not None else "")
    url = PANEL_ORIGIN + path if PANEL_ORIGIN else None
    fields = [(T("服务器"), label), (T("区域"), endpoint), (T("状态"), alert.detail)]
    if alert.tier is not None:
        fields.append((T("到期时间"), service["expiration"]))
        price = service["price"]
        due = FL.renewal_due(service)
        if due is not None and price.get("currency"):
            fields.append((T("续费报价"), f"{due:.2f} {price['currency']}"))
    fields.append((T("管理入口"), url or path))
    lines = [T("{0}：{1}", title, value) for title, value in fields]
    send(user_id, alert.event, "\n".join(lines), title=alert.title, link=url, category="system",
         card=TelegramCard(alert.title, tuple(fields)))


def scan_scope(user_id, cred_id, endpoint, updated_at, keys, prefs, lang):
    key = f"service_watch_state:{user_id}:{endpoint}"
    identity = [cred_id, updated_at.isoformat()]
    with SessionLocal() as db:
        snapshot = _object(db.get(AppSetting, key))
    previous = snapshot.get("services", {}) if snapshot.get("identity") == identity else {}
    reset = set()
    if snapshot.get("due_generation") != prefs["due_generation"]:
        reset.add("due")
    if snapshot.get("health_generation") != prefs["health_generation"]:
        reset.update(("bad", "maintenance", "traffic_seen", "throttle"))
    if reset:
        previous = {resource: {field: value for field, value in entry.items() if field not in reset}
                    for resource, entry in previous.items()}
    client = E.make_client(endpoint, *keys, timeout=(4, 10))
    today = dt.datetime.now(TZ).date()
    samples = []
    inventory = {}
    for kind, resource in (("dedicated", "/dedicated/server"), ("vps", "/vps")):
        names = A._soft(client, resource)
        if isinstance(names, list):
            inventory[kind] = {name for name in names if isinstance(name, str)}
    with lang_scope(lang), ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        jobs = [pool.submit(_inspect, client, endpoint, kind, name, prefs, today)
                for kind, names in inventory.items() for name in sorted(names)]
        for job in jobs:
            try:
                samples.append(job.result())
            except Exception:
                log.exception("Service inspection failed for %s", endpoint)
        kept = {resource: state for resource, state in previous.items()
                if resource.split(":", 1)[0] not in inventory or resource.split(":", 1)[1] in inventory[
                    resource.split(":", 1)[0]]}
        changes = []
        for service in samples:
            resource = service["kind"] + ":" + service["name"]
            kept[resource], alerts = observe(previous.get(resource, {}), service, today, prefs)
            changes.extend((service, alert) for alert in alerts)
        with SessionLocal.begin() as db:
            credential = db.get(Credential, cred_id)
            if not credential or credential.updated_at != updated_at or settings(db, user_id) != prefs:
                return
            aliases = SA.read(db, user_id, endpoint, [service["name"] for service, _ in changes])
            _put(db, key, {"identity": identity, "due_generation": prefs["due_generation"],
                          "health_generation": prefs["health_generation"], "services": kept})
        for service, alert in changes:
            _notify(user_id, endpoint, service, aliases.get(service["name"]), alert)


async def watch():
    while True:
        try:
            for scope in await asyncio.to_thread(_scopes):
                try:
                    await asyncio.to_thread(scan_scope, *scope)
                except Exception:
                    log.exception("Could not check services for %s", scope[2])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Could not load service watch preferences")
        await asyncio.sleep(PERIOD)
