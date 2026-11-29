"""Opt-in, read-only OVH account order changes using existing notification channels."""
import asyncio
import datetime as dt
import hashlib
import json
import logging
import secrets
import time

from sqlalchemy import select

from . import account as A
from . import ovh_engine as E
from .db import SessionLocal
from .i18n import T, ljoin
from .models import AppSetting, Credential, NotifySetting, Order, User
from .notify import send
from .security import dec
from .telegram_message import TelegramCard

PREF_PREFIX = "order_watch_prefs:"
LOOKBACK = dt.timedelta(days=30)
LIST_EVERY, QUICK, SLOW, BATCH = 300, 60, 300, 6
KNOWN = {"notPaid", "checking", "delivering", "delivered", "cancelled", "cancelling", "documentsRequested", "expired"}
TERMINAL = {"delivered", "cancelled", "expired"}
log = logging.getLogger("order_watch")


def _json(row):
    try:
        value = json.loads(row.value) if row else {}
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def settings(db, user_id):
    return _json(db.get(AppSetting, PREF_PREFIX + str(user_id)))


def save_settings(db, user_id, enabled, expired):
    key = PREF_PREFIX + str(user_id)
    row = db.get(AppSetting, key)
    old = _json(row)
    generation = old.get("generation") if old.get("enabled") == enabled else None
    value = json.dumps({"enabled": enabled, "expired": expired, "generation": generation or secrets.token_hex(8)})
    if row:
        row.value = value
    else:
        db.add(AppSetting(key=key, value=value))


def _scopes():
    with SessionLocal() as db:
        rows = db.execute(select(User.id, Credential, NotifySetting, AppSetting)
                          .select_from(User)
                          .join(Credential, Credential.user_id == User.id)
                          .join(NotifySetting, NotifySetting.user_id == User.id)
                          .join(AppSetting, AppSetting.key == PREF_PREFIX + User.id.cast(AppSetting.key.type))
                          .where(User.is_active.is_(True))).all()
        scopes = []
        for user_id, cred, notify, row in rows:
            opt = _json(row)
            if not opt.get("enabled") or not (notify.webhook_url_enc or notify.telegram_token_enc and notify.telegram_chat_id):
                continue
            credentials = tuple(dec(value) for value in (cred.app_key_enc, cred.app_secret_enc, cred.consumer_key_enc))
            if all(credentials):
                identity = hashlib.sha256(cred.consumer_key_enc.encode()).hexdigest()
                scopes.append((user_id, cred.endpoint, credentials, identity, opt))
        return scopes


def _steps(client, path):
    data = A._soft(client, path + "/followUp")
    if not isinstance(data, list):
        return None
    criteria = ("FRAUD_MANUAL_REVIEW", "FRAUD_DOCS_REQUESTED", "FRAUD_REFUSED")
    steps = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("step") in ("VALIDATED", "DELIVERING") and item.get("status") in ("DOING", "DONE"):
            steps[item["step"]] = item["status"]
        for event in item.get("history") or []:
            if isinstance(event, dict) and event.get("label") in criteria:
                steps[event["label"]] = "seen"
    return steps


def _observe(client, oid, record, local, now, include_expired):
    path = f"/me/order/{oid}"
    previous = record.get("status")
    cached = local and local[1] and local[1] != "timeout"
    status = local[0] if cached else A._soft(client, path + "/status")
    if status not in KNOWN:
        return {**record, "next": now + QUICK}, ""
    if status == "notPaid":
        meta = A._soft(client, path, {}) or {}
        status = A.effective_order_status(status, meta.get("expirationDate"), dt.datetime.fromtimestamp(now, dt.timezone.utc))
    steps = _steps(client, path) if status in ("checking", "delivering") else None
    past_steps = record.get("steps")
    item = {**record, "status": status, "next": now + (SLOW if status == "notPaid" else QUICK)}
    if steps is not None:
        item["steps"] = steps
    if status in TERMINAL:
        item["next"] = -1
    if status == "expired" and not include_expired:
        return item, ""
    label = A.ORDER_STATUS_CN.get(status, status)
    changes = []
    if not previous:
        if record.get("announce") and not local:
            changes.append(T("新订单 · {0}", label))
    elif previous != status and (not local or status != "delivered" and (previous, status) != ("notPaid", "checking")):
        changes.append(T("{0} → {1}", A.ORDER_STATUS_CN.get(previous, previous), label))
    if steps is not None and (past_steps is not None or previous == "notPaid"):
        past_steps = past_steps or {}
        if steps.get("VALIDATED") == "DONE" and past_steps.get("VALIDATED") != "DONE":
            changes.append(T("审核通过"))
        if steps.get("DELIVERING") == "DOING" and past_steps.get("DELIVERING") != "DOING" and status == previous:
            changes.append(T("开始交付"))
        for flag, advice in (("FRAUD_MANUAL_REVIEW", T("需要人工审核")),
                             ("FRAUD_DOCS_REQUESTED", T("需提交补充验证材料")),
                             ("FRAUD_REFUSED", T("风控审核未通过"))):
            if flag in steps and flag not in past_steps and (flag != "FRAUD_DOCS_REQUESTED" or status != "documentsRequested"):
                changes.append(advice)
    return item, ljoin(" · ", changes)


def scan_account(user_id, endpoint, credentials, identity, opt):
    key = f"order_watch_state:{user_id}:{endpoint}"
    with SessionLocal() as db:
        state = _json(db.get(AppSetting, key))
    if (state.get("identity"), state.get("generation")) != (identity, opt["generation"]):
        state = {"identity": identity, "generation": opt["generation"], "next_list": 0, "orders": {}}
    records = state["orders"]
    now = time.time()
    client = E.make_client(endpoint, *credentials, timeout=(4, 8))
    if state["next_list"] <= now:
        since = (dt.datetime.now(dt.timezone.utc) - LOOKBACK).date().isoformat()
        try:
            listing = A._get(client, "/me/order", **{"date.from": since})
        except Exception:
            listing = None
        if isinstance(listing, list):
            ordered = sorted({value for value in listing if type(value) is int and value > 0}, reverse=True)
            current = {oid: item for oid, item in records.items() if item.get("seen", 0) >= now - LOOKBACK.total_seconds()}
            for oid in ordered:
                key_id = str(oid)
                item = records.get(key_id, {"next": 0, "announce": state.get("listed", False)})
                current[key_id] = {**item, "seen": now}
            records = state["orders"] = current
            state["visible"] = [str(oid) for oid in ordered]
            state["listed"] = True
        state["next_list"] = now + LIST_EVERY
    due = sorted((records[oid]["next"], int(oid)) for oid in state.get("visible", []) if 0 <= records[oid]["next"] <= now)
    changes = []
    if due:
        ids = [str(oid) for _, oid in due[:BATCH]]
        with SessionLocal() as db:
            matched = db.execute(select(Order.order_id, Order.ovh_status, Order.track_state)
                                 .where(Order.user_id == user_id, Order.endpoint == endpoint, Order.order_id.in_(ids))).all()
        existing = {oid: (status, track) for oid, status, track in matched}
        for oid in ids:
            records[oid], description = _observe(client, oid, records[oid], existing.get(oid), now, opt.get("expired"))
            if description:
                changes.append((f"#{oid}", description))
    with SessionLocal() as db:
        latest = settings(db, user_id)
        if not latest.get("enabled") or latest.get("generation") != opt["generation"] or latest.get("expired") != opt.get("expired"):
            return
        key_data = db.scalar(select(Credential.consumer_key_enc).where(Credential.user_id == user_id, Credential.endpoint == endpoint))
        if not key_data or hashlib.sha256(key_data.encode()).hexdigest() != identity:
            return
        row = db.get(AppSetting, key)
        encoded = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        if row:
            row.value = encoded
        else:
            db.add(AppSetting(key=key, value=encoded))
        db.commit()
    if changes:
        title = T("OVH 订单状态更新")
        context = T("区域 {0}", endpoint)
        lines = [T("{0} · {1}", label, value) for label, value in changes]
        send(user_id, "ORDER_STATUS_CHANGED", ljoin("\n", lines), title=title, category="order", force=True,
             data={"endpoint": endpoint, "orderIds": [label[1:] for label, _ in changes]},
             card=TelegramCard(title, tuple(changes), context=context))


async def watch():
    while True:
        try:
            for scope in await asyncio.to_thread(_scopes):
                try:
                    await asyncio.to_thread(scan_account, *scope)
                except Exception:
                    log.exception("could not monitor OVH orders for %s", scope[1])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("could not read order watch preferences")
        await asyncio.sleep(30)
