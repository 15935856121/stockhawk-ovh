"""Per-user notifications by category: Telegram bot and/or a generic JSON webhook.

Categories (each switchable per user): stock 有货 / order 提交订单 / paid 付款 / delivered 交付 / system 任务提醒.
有货 is debounced per (user, key) so a flapping stock signal doesn't spam."""
from __future__ import annotations

import base64
import datetime as dt
import hmac
import json
import logging
import re
import threading
import time
from urllib.parse import unquote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx

from .config import APP_TZ
from .db import SessionLocal
from .models import NotifySetting, User
from .netguard import Blocked, post_json
from .security import dec
from .i18n import T, TDict, lang_scope, norm, relang
from . import stockcard
from .telegram_message import ShareCard, TelegramCard
from .telegram_download import url_for as share_url_for

log = logging.getLogger("notify")

CATEGORIES = TDict({"stock": "有货通知", "order": "提交订单通知", "paid": "付款通知", "delivered": "交付通知", "system": "任务提醒"})
CATEGORY_HELP = TDict({"stock": "任务匹配到库存时（同一型号默认 10 分钟内只提醒一次）",
                 "order": "订单提交成功：订单号、金额、付款链接；只下单不付款模式也会提醒去付款",
                 "paid": "订单付款成功（自动扣款或你在 OVH 手动付款后检测到）",
                 "delivered": "交付完成时发送订购规格与 OVH 硬件记录",
                 "system": "结账结果不确定、密钥失效、任务完成或出错"})
EVENT_CATEGORY = {"STOCK_FOUND": "stock", "PREVIEW_OK": "stock",
                  "ORDER_PLACED": "order", "ORDER_UNPAID": "order", "ORDER_OVER_CAP": "order",
                  "ORDER_PAID": "paid", "DELIVERED": "delivered",
                  "PENDING_CONFIRM": "system", "AUTH_FAIL": "system", "DONE": "system", "TASK_ERROR": "system", "PLAN_RETIRED": "system"}
IMPORTANT = set(EVENT_CATEGORY) | {"TEST"}
WEBHOOK_FORMATS = ("generic", "bark", "feishu", "wecom", "discord", "ntfy")
TZ = ZoneInfo(APP_TZ)
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
URGENT = {"ORDER_UNPAID", "PENDING_CONFIRM", "AUTH_FAIL", "SERVICE_HEALTH_CRIT", "SERVICE_DUE_URGENT", "TEST"}
ROUTINE = {"STOCK_FOUND", "PREVIEW_OK", "ORDER_STATUS_CHANGED"}
COLOR = {"P0": ("red", 0xC4291C), "P1": ("orange", 0xA35B00), "P2": ("blue", 0x2359C2)}
POSITIVE = {"ORDER_PAID", "DELIVERED", "SERVICE_RECOVERED"}
_last: dict[tuple, float] = {}
_lock = threading.Lock()


def _scrub(s: str, *secrets: str) -> str:
    for x in secrets:
        if x:
            s = s.replace(x, "***")
    return re.sub(r"bot\d+:[\w-]{20,}", "bot***", s)


def _debounced(user_id: int, key: str, gap: int) -> bool:
    now = time.time()
    with _lock:
        k = (user_id, key)
        if gap > 0 and now - _last.get(k, 0) < gap:
            return True
        _last[k] = now
        if len(_last) > 5000:
            for kk in [kk for kk, v in _last.items() if now - v > 3600]:
                _last.pop(kk, None)
    return False


def valid_clock_time(value):
    return isinstance(value, str) and _CLOCK.fullmatch(value) is not None


def in_quiet_hours(now_local_hm, start_hm, end_hm):
    if not all(valid_clock_time(value) for value in (now_local_hm, start_hm, end_hm)):
        return False
    if start_hm <= end_hm:
        return start_hm <= now_local_hm <= end_hm
    return now_local_hm >= start_hm or now_local_hm <= end_hm


def _now():
    return dt.datetime.now(TZ)


def _delivery(settings, event):
    priority = "P0" if event in URGENT else "P2" if event in ROUTINE else "P1"
    enabled, start, end = settings["quiet"]
    quiet = bool(enabled and in_quiet_hours(_now().strftime("%H:%M"), start, end))
    return priority, quiet and priority == "P2", quiet and priority == "P1"


def ntfy_destination(hook):
    parts = urlsplit(hook)
    base, _, token = parts.path.rstrip("/").rpartition("/")
    topic = unquote(token)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
        raise ValueError("ntfy requires a topic in the webhook URL")
    return urlunsplit((parts.scheme, parts.netloc, base + "/", parts.query, "")), topic


def webhook_request(adapter, hook, generic, secret, priority, *, now=None):
    """Map a notification to the configured vendor without changing legacy JSON."""
    if adapter == "generic":
        return hook, generic, {}
    title, text, link = generic["title"], generic["text"], generic.get("link")
    link = link if isinstance(link, str) and link.startswith(("https://", "http://")) else None
    tint, color = ("green", 0x1A7F45) if generic["event"] in POSITIVE else COLOR[priority]
    headers = {}
    if adapter == "bark":
        payload = {"title": title, "body": text, "group": "StockHawk",
                   "level": "timeSensitive" if priority == "P0" else "active"}
        if link:
            payload["url"] = link
    elif adapter == "feishu":
        elements = [{"tag": "markdown", "content": text}]
        if link:
            elements.append({"tag": "action", "actions": [
                {"tag": "button", "text": {"tag": "plain_text", "content": T("打开链接")}, "url": link}]})
        payload = {"msg_type": "interactive", "card": {
            "header": {"template": tint, "title": {"tag": "plain_text", "content": title}}, "elements": elements}}
        if secret:
            stamp = str(int(time.time() if now is None else now))
            sign = hmac.digest(f"{stamp}\n{secret}".encode(), b"", "sha256")
            payload.update(timestamp=stamp, sign=base64.b64encode(sign).decode("ascii"))
    elif adapter == "wecom":
        payload = {"msgtype": "markdown", "markdown": {"content": f"### {title}\n{text}"}}
    elif adapter == "discord":
        embed = {"title": title[:256], "description": text[:4096], "color": color, "timestamp": generic["ts"]}
        if link:
            embed["url"] = link
        payload = {"embeds": [embed]}
    elif adapter == "ntfy":
        hook, topic = ntfy_destination(hook)
        urgency = 5 if priority == "P0" else 3
        payload = {"topic": topic, "title": title, "message": text, "priority": urgency}
        if link:
            payload["click"] = link
        headers["Priority"] = str(urgency)
        if secret:
            headers["Authorization"] = "Bearer " + secret
    else:
        raise ValueError("Unsupported webhook format")
    return hook, payload, headers


def _webhook_error(settings, generic, priority):
    try:
        hook, payload, headers = webhook_request(
            settings["format"], settings["hook"], generic, settings["secret"], priority)
        response = post_json(hook, payload, headers=headers) if headers else post_json(hook, payload)
        if not 200 <= response.status_code < 300:
            return f"Webhook HTTP {response.status_code}"
        provider_codes = {"bark": ("code", 200), "feishu": ("code", 0), "wecom": ("errcode", 0)}
        if settings["format"] in provider_codes:
            field, expected = provider_codes[settings["format"]]
            result = response.json()
            provider_code = result.get(field) if isinstance(result, dict) else None
            if provider_code is None and settings["format"] == "feishu" and isinstance(result, dict):
                provider_code = result.get("StatusCode")
            if provider_code != expected:
                return f"Webhook {settings['format']}: " + (f"code {provider_code}" if type(provider_code) is int else "invalid response")
    except Blocked as exc:
        return T("Webhook 地址被拒绝: {0}", exc)
    except Exception as exc:
        return f"Webhook: {type(exc).__name__}"
    return ""


def _settings(user_id: int) -> dict | None:
    with SessionLocal() as db:
        ns = db.get(NotifySetting, user_id)
        if not ns:
            return None
        u = db.get(User, user_id)
        return {"lang": norm(ns.lang or (u.lang if u else "") or None), "token": dec(ns.telegram_token_enc),
                "chat": ns.telegram_chat_id, "hook": dec(ns.webhook_url_enc),
                "format": ns.webhook_format if ns.webhook_format in WEBHOOK_FORMATS else "generic",
                "secret": dec(ns.webhook_secret_enc), "quiet": (ns.quiet_enabled, ns.quiet_start, ns.quiet_end), "ns": {
                    c: getattr(ns, f"notify_{c}", True) for c in CATEGORIES},
                "gap": ns.stock_debounce if ns.stock_debounce is not None else 600}


def tg_call(token: str, method: str, payload: dict, *, attachment: tuple[str, bytes, str] | None = None) -> tuple[dict | None, str]:
    """Telegram Bot API call -> (result, error). Errors never contain the token."""
    try:
        url = f"https://api.telegram.org/bot{token}/{method}"
        if attachment is None:
            r = httpx.post(url, json=payload, timeout=10)
        else:
            data = {key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list, bool)) else str(value)
                    for key, value in payload.items()}
            r = httpx.post(url, data=data, files={"share_png": attachment}, timeout=10)
        try:
            j = r.json()
        except Exception:
            j = {}
        if r.status_code != 200 or not j.get("ok", False):
            return None, _scrub(f"Telegram HTTP {r.status_code} {str(j.get('description', ''))[:160]}", token)
        return j.get("result") or {}, ""
    except Exception as e:
        return None, f"Telegram: {type(e).__name__}"


def _rich_rejected(error: str) -> bool:
    return error.startswith(("Telegram HTTP 400 ", "Telegram HTTP 404 "))


def _send_rich(token, method, payload, share: ShareCard | None):
    if share is not None:
        try:
            from .telegram_export import render_png
            png = render_png(share)
        except Exception as exc:
            log.warning("Telegram share PNG unavailable: %s", type(exc).__name__)
        else:
            content = payload["rich_message"]
            with_image = {
                **content, "html": content["html"] + '\n<tg-document src="tg://document?id=share-png"/>',
                "media": [{"id": "share-png", "media": {"type": "document", "media": "attach://share_png"}}],
            }
            buttons = payload.get("reply_markup", {}).get("inline_keyboard", [])
            prepared = payload
            if url := share_url_for(share):
                prepared = {**payload, "reply_markup": {"inline_keyboard": [
                    *buttons, [{"text": T("下载脱敏图片"), "url": url}],
                ]}}
            attachment = (T("保存脱敏图片.png"), png, "image/png")
            result, error = tg_call(token, method, {**prepared, "rich_message": with_image}, attachment=attachment)
            if url and any(detail in error.lower() for detail in ("button_url_invalid", "wrong http url")):
                prepared = payload
                result, error = tg_call(token, method, {**prepared, "rich_message": with_image}, attachment=attachment)
            if not _rich_rejected(error) and "chat_send_docs_forbidden" not in error.lower():
                return result, error
            log.warning("Telegram rejected the share attachment: %s", error)
            payload = prepared
    return tg_call(token, method, payload)


def _send_telegram(token, chat, card, text, keyboard=(), *, text_buttons=False, silent=False):
    payload = {"chat_id": chat, "rich_message": card.render_rich()}
    if silent:
        payload["disable_notification"] = True
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    result, error = _send_rich(token, "sendRichMessage", payload, card.share)
    if not _rich_rejected(error):
        return result, error, True
    # Definite rejection is safe to fall back from. A timeout could already have posted the card.
    payload = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if silent:
        payload["disable_notification"] = True
    if keyboard and text_buttons:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    result, error = tg_call(token, "sendMessage", payload)
    return result, error, False


# ---------------------------------------------------------------- restock cards (send, then edit when sold out)
_cards: dict[str, dict] = {}          # ref -> {"token", "chat", "mid", "info", "lang"}
_pending: dict[str, threading.Event] = {}
CARD_KEEP = 2000


def _local(ts: float) -> str:
    from zoneinfo import ZoneInfo
    from .config import APP_TZ
    try:
        tz = ZoneInfo(APP_TZ)
    except Exception:
        tz = dt.timezone.utc
    return dt.datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M:%S")


def send_card(user_id: int, info: dict, *, ref: str, dedupe_key: str | None = None, event: str = "STOCK_FOUND",
              force: bool = False) -> list[str]:
    """Restock card (stockcard.render) to Telegram with order buttons; the message id is kept under `ref` so
    mark_sold() can strike it through later. The webhook gets the same text as plain lines + the raw fields."""
    ev = _pending.setdefault(ref, threading.Event())
    try:
        st = _settings(user_id)
        if not st:
            return []
        priority, skip, silent = _delivery(st, "TEST" if force and info.get("sample") else event)
        if skip:
            return []
        if not force:
            if st["ns"].get("stock") is False:
                return []
            if _debounced(user_id, dedupe_key or ref, st["gap"]):
                return []
        info = {**info, "detected": info.get("detected") or _local(info.get("ts") or time.time())}
        with lang_scope(st["lang"]):
            info_l = {k: relang(v, st["lang"]) if isinstance(v, str) else v for k, v in info.items()}
            # language-dependent labels are built here, inside the notification language
            from . import labels as LB
            from .dcmap import SITES
            from .ovh_engine import dc_label
            info_l["memory"] = LB.ram_label(info.get("memory_code") or "") or info.get("memory") or ""
            info_l["storage"] = LB.disk_label(info.get("storage_code") or "") or info.get("storage") or ""
            site = SITES.get(info.get("dc") or "")
            info_l["city"] = info.get("city") or (site[0] if site else "")
            if info.get("others_codes"):
                info_l["others"] = ", ".join(dc_label(d) for d in info["others_codes"])
            if isinstance(info.get("order"), dict):   # buttons: labels in the notification language
                info_l["links"] = stockcard.order_links(**info["order"])
            card, plain, kb = stockcard.notice(info_l)
            card_title = T("OVH 补货通知")
        errors = []
        if st["token"] and st["chat"]:
            with lang_scope(st["lang"]):
                res, err, rich = _send_telegram(st["token"], st["chat"], card, card.render(), kb, text_buttons=True, silent=silent)
            if err:
                errors.append(err)
            elif res.get("message_id"):
                with _lock:
                    _cards[ref] = {"token": st["token"], "chat": st["chat"], "mid": res["message_id"], "info": info_l,
                                   "lang": st["lang"], "user": user_id, "rich": rich}
                    while len(_cards) > CARD_KEEP:
                        _cards.pop(next(iter(_cards)))
        if st["hook"]:
            with lang_scope(st["lang"]):
                error = _webhook_error(st, {"event": event, "category": "stock",
                    "categoryName": CATEGORIES.get("stock"), "lang": st["lang"], "title": card_title,
                    "text": plain, "link": (info_l.get("links") or [(None, None)])[0][1], "data": info_l,
                    "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}, priority)
            if error:
                errors.append(error)
        errors = [_scrub(e, st["token"], st["hook"], st["secret"]) for e in errors]
        for e in errors:
            log.warning("notify card user=%s: %s", user_id, e)
        return errors
    finally:
        ev.set()


def mark_sold(ref: str, ts: float | None = None, wait: float = 30.0) -> list[str]:
    """Edit the restock card sent under `ref`: body struck through + "已被抢完：<time>", buttons removed.
    Waits (briefly) for a send that is still in flight; no card (debounced / Telegram off) -> nothing to do."""
    ev = _pending.get(ref)
    if ev:
        ev.wait(wait)
    with _lock:
        c = _cards.pop(ref, None)
        _pending.pop(ref, None)
    if not c:
        return []
    common = {"chat_id": c["chat"], "message_id": c["mid"], "reply_markup": {"inline_keyboard": []}}
    with lang_scope(c["lang"]):
        sold_at = _local(ts or time.time())
        card, _, _ = stockcard.notice(c["info"], sold_at=sold_at)
        err = ""
        if c.get("rich"):
            _, err = _send_rich(c["token"], "editMessageText",
                                {**common, "rich_message": card.render_rich(sold_at=sold_at)}, card.share)
        if not c.get("rich") or _rich_rejected(err):
            _, err = tg_call(c["token"], "editMessageText", {**common, "text": card.render(sold_at=sold_at),
                                                             "parse_mode": "HTML", "disable_web_page_preview": True})
    if err:
        log.warning("notify card edit user=%s: %s", c.get("user"), err)
        return [err]
    return []


def format_message(category: str, title: str, lines: list[str], link: str | None = None,
                   *, card: TelegramCard | None = None) -> tuple[str, str]:
    """-> (telegram HTML, plain text)"""
    head = T("【{0}】{1}", CATEGORIES.get(category, T("通知")), title)
    plain = "\n".join([head, *lines] + ([link] if link else []))
    card = card or TelegramCard(title, notes=tuple(lines))
    label = _link_label(category)
    return card.render(link=link, link_label=label), plain


def _link_label(category):
    return T("查看 OVH 订单") if category in ("order", "paid", "delivered") else T("打开链接")


def send(user_id: int, event: str, text: str, data: dict | None = None, *, title: str = "",
         link: str | None = None, dedupe_key: str | None = None, category: str | None = None,
         force: bool = False, card: TelegramCard | None = None) -> list[str]:
    """Blocking send; returns error strings (empty = sent, skipped by a switch, or nothing configured)."""
    cat = category or EVENT_CATEGORY.get(event, "system")
    errors: list[str] = []
    st = _settings(user_id)
    if not st:
        return errors
    lang, token, chat, hook = (st[field] for field in ("lang", "token", "chat", "hook"))
    priority, skip, silent = _delivery(st, event)
    if skip:
        return errors
    if not force:
        if st["ns"].get(cat) is False:
            return errors
        if cat == "stock" and _debounced(user_id, dedupe_key or text[:120], st["gap"]):
            return errors
    with lang_scope(lang):
        text, title = relang(text or "", lang), relang(title or "", lang)
        lines = [x for x in text.splitlines() if x.strip()]
        card = card or TelegramCard(title or event, notes=tuple(lines))
        tg, plain = format_message(cat, title or event, lines, link, card=card)
        cat_name = CATEGORIES.get(cat)
        if token and chat:
            keyboard = [[{"text": relang(label, lang), "url": url}] for label, url in card.actions
                        if url.startswith(("https://", "http://"))]
            if link and link.startswith(("https://", "http://")) and not any(row[0]["url"] == link for row in keyboard):
                keyboard.append([{"text": _link_label(cat), "url": link}])
            _, error, _ = _send_telegram(token, chat, card, tg, keyboard, text_buttons=bool(card.actions), silent=silent)
            if error:
                errors.append(error)
        if hook:
            error = _webhook_error(st, {"event": event, "category": cat, "categoryName": cat_name,
                "lang": lang, "title": title or event, "text": plain, "link": link, "data": data or {},
                "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}, priority)
            if error:
                errors.append(error)
    errors = [_scrub(e, token, hook, st["secret"]) for e in errors]
    for e in errors:
        log.warning("notify user=%s cat=%s: %s", user_id, cat, e)
    return errors


SAMPLES = TDict({
    "stock": ("RISE-1 有货", ["任务 #3 Rise 欧洲", "RISE-1 [24rise01-v2] 法国 GRA 现货·少量", "32 GB / 2×512 GB NVMe", "（这是一条测试消息）"], None),
    "order": ("订单已提交 #231890455", ["任务 #3 Rise 欧洲", "RISE-1 法国 GRA · 32 GB / 2×512 GB NVMe", "首期含税 €140.20（≈ ¥1029.36）",
                                       "付款方式：只下单不付款，请尽快到 OVH 付款", "（这是一条测试消息）"],
              "https://www.ovh.com/manager/#/billing/orders"),
    "paid": ("订单 #231890455 已付款", ["RISE-1 法国 GRA", "OVH 状态：交付中", "（这是一条测试消息）"], None),
    "delivered": ("服务器已交付 ns3141592.ip-203-0-113.eu", ["RISE-1 法国 GRA · 订单 #231890455",
                                                          "OVH 硬件记录：Intel Xeon-E 2386G 6C/12T · 64 GB · 2×512 GB NVMe",
                                                          "官方配置：Intel Xeon-E 2386G 6C/12T · 32 GB · 2×512 GB NVMe",
                                                          "OVH 记录显示升级", "内存 32 GB → 64 GB", "（这是一条测试消息）"], None),
    "system": ("任务 #3 已完成", ["已达到最大下单数 1，任务结束", "（这是一条测试消息）"], None),
})


SAMPLE_CARD = {"name": "KS-LE-B", "public_model": "KS-LE-B", "cpu": "Intel Xeon-E 2274G",
               "memory_code": "ram-32g-ecc-2666", "storage_code": "softraid-2x4000sa", "sample": True,
               "dc": "rbx", "availability": "1H-low", "sym": "€", "price": 25.99, "setup": 0.0, "cny_price": "≈ ¥190.82",
               "order": {"endpoint": "ovh-eu", "subsidiary": "IE", "plan_code": "24sklb01", "catalog_type": "eco", "dc": "rbx",
                         "region": "europe"}}


def send_test(user_id: int, category: str) -> list[str]:
    if category == "stock":   # the real restock card layout (with order buttons)
        return send_card(user_id, {**SAMPLE_CARD, "mode": T("这是一条测试消息")}, ref=f"test:{user_id}:{time.time()}", force=True)
    title, lines, link = dict.__getitem__(SAMPLES, category)   # untranslated ids; send() renders them in the notify language
    title, lines = T(title), [T(x) for x in lines]
    return send(user_id, "TEST", "\n".join(lines), title=title, link=link, category=category, force=True,
                card=sample_telegram_card(category))


def sample_telegram_card(category: str) -> TelegramCard:
    model = "RISE-1"
    location = (T("机房"), T("法国 GRA"))
    fields = ((T("订单号"), "#231890455"), location, (T("首期含税"), "€140.20 (≈ ¥1029.36)"))
    context = T("这是一条测试消息")
    if category == "order":
        title = T("已下单 · {0}", model)
        config = (T("配置"), "32 GB · 2×512 GB NVMe")
        return TelegramCard(title, fields + (
            config,
            (T("付款状态"), T("待手动付款")), (T("任务进度"), "1/1"),
        ), context=context, share=ShareCard(title, (location, config), sample=True))
    if category == "paid":
        title = T("已付款 · {0}", model)
        return TelegramCard(title, fields + (
            (T("OVH 状态"), T("交付中")),
        ), context=context, share=ShareCard(title, (location,), sample=True))
    if category == "delivered":
        title = T("已交付 · {0}", model)
        spec = (
            (T("OVH 硬件记录"), "Intel Xeon-E 2386G · 64 GB · 2×512 GB NVMe"),
            (T("OVH 登记带宽"), T("上行 {0} · 下行 {1}", "1 Gbps", "1 Gbps")),
            (T("目录配置"), "Intel Xeon-E 2386G · 32 GB · 2×512 GB NVMe"),
        )
        return TelegramCard(title, fields + ((T("服务器"), "ns3141592.ip-203-0-113.eu"), ("IP", "203.0.113.18"), *spec),
                            (T("OVH 记录显示升级"), T("内存 32 GB → 64 GB")),
                            context, ShareCard(title, (location, *spec), sample=True))
    return TelegramCard(T("任务 #3 已完成"), notes=(T("已达到最大下单数 1，任务结束"),), context=context)
