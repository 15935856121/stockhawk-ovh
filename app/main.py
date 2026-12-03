"""FastAPI app: StockHawk for OVH, multi-user OVH stock watcher / auto-order web UI."""
from __future__ import annotations

import asyncio
import json
import datetime as dt
import logging
import math
import re
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from ovh.exceptions import ResourceNotFoundError
from pydantic import ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile
from starlette.middleware.sessions import SessionMiddleware

from . import config
from . import qr_svg
from . import totp as TO
from . import ovh_engine as E
from .catalog import cur_symbol, find_plan_successors, get_catalog, plan_detail, plan_summaries
from .db import Base, SessionLocal, auto_migrate, engine, get_db
from .models import AppSetting, AuditLog, Credential, NotifySetting, Order, Task, TaskLog, User, UserSshKey, plan_price_cap, task_plans, utcnow
from .notify import (CATEGORIES, CATEGORY_HELP, WEBHOOK_FORMATS, ntfy_destination,
                     valid_clock_time, send_test as notify_send_test)
from .netguard import check_url
from .tracker import tracker, check_order, requeue_unverified_deliveries
from .poller import fetch_once, hub, public_inventory
from .proxy import CloudflareProxy
from .security import SESSION_SECRET, USERNAME_RE, check_password, csrf_ok, dec, enc, hash_password, mask, new_csrf, password_problem
from .worker import manager
from . import account as A
from . import ovh_views as OV
from . import service_details as SD
from . import server_backup as SB
from . import server_ip as SIP
from . import restock_history as RH
from . import retired_plans as RP
from . import install_storage as IS
from . import server_virtual as SV
from . import telegram_download as TD
from . import order_watch as OW
from . import service_watch as SW
from . import server_aliases as SA
from . import ssh_keys as SK
from . import support as SP
from . import order_payments as OP
from . import task_exchange as TX
from . import fleet as FL
from . import hardware_compare as HW
from . import fx as FX
from . import labels as LB
from . import pricing as P
from . import dcmap as DCM
from .i18n import T, TDict, get_lang, ljoin, js_catalog, lang_scope, norm, set_lang, tr

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
TZ = ZoneInfo(config.APP_TZ)
BASE_DIR = __file__.rsplit("/", 1)[0]


@asynccontextmanager
async def lifespan(app: FastAPI):
    auto_migrate()
    _secure_files()
    await asyncio.to_thread(requeue_unverified_deliveries)
    await manager.resume_all()
    tracker.start()
    yield
    await tracker.stop()
    await manager.shutdown()
    await hub.close()


def _secure_files() -> None:
    """SQLite database, WAL files and the data dir readable by the app user only."""
    import os
    try:
        os.chmod(config.DATA_DIR, 0o700)
        for name in os.listdir(config.DATA_DIR):
            path = os.path.join(config.DATA_DIR, name)
            if os.path.isfile(path) and (name.startswith("app.db") or name.endswith(".json")):
                os.chmod(path, 0o600)
    except OSError:
        pass


app = FastAPI(title="StockHawk for OVH", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, session_cookie="ovhsn_session",
                   max_age=14 * 86400, same_site="lax", https_only=config.COOKIE_SECURE)
app.mount("/static", StaticFiles(directory=f"{BASE_DIR}/static"), name="static")
templates = Jinja2Templates(directory=f"{BASE_DIR}/templates")


def _aware(v):
    if isinstance(v, (int, float)):
        return dt.datetime.fromtimestamp(v, dt.timezone.utc)
    return v.replace(tzinfo=dt.timezone.utc) if v.tzinfo is None else v


def localtime(v):
    if not v:
        return "-"
    return _aware(v).astimezone(TZ).strftime("%m-%d %H:%M:%S")


def iso(v):
    return _aware(v).isoformat(timespec="seconds") if v else None


def time_tag(v):
    """<time> that app.js re-renders in the BROWSER's time zone (server zone text as fallback)."""
    if not v:
        return "-"
    return Markup('<time datetime="{}" data-lt>{}</time>').format(iso(v), localtime(v))


templates.env.filters["lt"] = time_tag
def order_money(o) -> dict:
    """Price of an Order row in its catalog currency plus the CNY line (never blocks on the FX API)."""
    try:
        d = json.loads(o.detail or "{}")
    except Exception:
        d = {}
    code = FX.currency_for(d.get("subsidiary"), code=d.get("currency"))
    v = o.price_with_tax
    return {"text": f"{cur_symbol(code)}{v:.2f}" if v is not None else "-", "cny": FX.cny(v, code), "code": code}


templates.env.globals["order_money"] = order_money
templates.env.tests["search"] = lambda v, pat: re.search(pat, str(v or "")) is not None
templates.env.filters["iso"] = iso
templates.env.globals.update(_=T, tr=tr, LANG=get_lang, I18N_JS=js_catalog)
templates.env.globals.update(DC_LABEL=E.DC_LABEL, ENDPOINTS=E.ENDPOINTS, SUBSIDIARIES=E.SUBSIDIARIES,
                             CATALOG_TYPES=E.CATALOG_TYPES, MIN_POLL=config.MIN_POLL_INTERVAL, TZNAME=config.APP_TZ)

STATUS_CN = TDict({"stopped": "已停止", "running": "运行中", "done": "已完成", "error": "出错",
             "pending_confirm": "待人工确认", "starting": "启动中", "checkout": "结账中"})
templates.env.globals["STATUS_CN"] = STATUS_CN
templates.env.globals["VAT_TABLE"] = P.VAT
PAY_MODE_CN = TDict({"notify": "仅提醒", "dry": "只预览", "order": "只下单不付款", "pay": "下单并自动付款"})
templates.env.globals["PAY_MODE_CN"] = PAY_MODE_CN
templates.env.globals["MANAGER_URLS"] = A.MANAGER_URLS
templates.env.globals["VPS_MANAGER_URLS"] = OV.VPS_MANAGER_URLS
DURATION_CN = TDict({"P1M": "1 个月", "P3M": "3 个月", "P6M": "6 个月", "P12M": "12 个月", "P24M": "24 个月"})
PRICING_MODE_CN = TDict({"default": "按月付", "upfront12": "预付 12 个月", "upfront24": "预付 24 个月"})
templates.env.globals["DURATION_CN"] = DURATION_CN
templates.env.globals["PRICING_MODE_CN"] = PRICING_MODE_CN


def tg_status(db, user_id: int) -> tuple[bool, str]:
    """Can a 仅提醒 (notify-only) task reach the owner? -> (ok, reason). Needs a Telegram bot token + chat id and
    the 有货通知 category switched on."""
    ns = db.get(NotifySetting, user_id)
    if not ns or not (ns.telegram_chat_id or "").strip() or not dec(ns.telegram_token_enc or ""):
        return False, tr("还没有配置 Telegram 通知")
    if ns.notify_stock is False:
        return False, tr("「有货通知」已关闭")
    return True, ""


UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def _same_origin(request: Request) -> bool:
    """Defence in depth next to the CSRF token: a browser POST must come from our own origin."""
    src = request.headers.get("origin") or request.headers.get("referer")
    if not src or src == "null":
        return src is None   # no header (non-browser client): rely on the CSRF token; "null" origin: refuse
    host = request.headers.get("x-forwarded-host") if config.TRUST_PROXY else None
    host = (host or request.headers.get("host") or "").lower()
    parts = urlsplit(src)
    if parts.netloc.lower() == host:
        return True
    return f"{parts.scheme}://{parts.netloc}".lower() in config.ALLOWED_ORIGINS


LANG_COOKIE = "ovhsn_lang"


def lang_cookie(resp, lang: str) -> None:
    resp.set_cookie(LANG_COOKIE, norm(lang), max_age=365 * 86400, samesite="lax", httponly=True,
                    secure=config.COOKIE_SECURE, path="/")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    set_lang(request.cookies.get(LANG_COOKIE))   # English unless this browser/user picked Chinese (never Accept-Language)
    if request.method in UNSAFE and not _same_origin(request):
        return JSONResponse({"error": T("跨站请求被拒绝")}, status_code=403)
    nonce = secrets.token_urlsafe(16)
    request.state.csp_nonce = nonce
    resp = await call_next(request)
    h = resp.headers
    h.setdefault("Content-Security-Policy",
                 f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
                 "img-src 'self' data:; connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; "
                 "frame-ancestors 'none'; form-action 'self'")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "same-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    if config.COOKIE_SECURE:
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    if not request.url.path.startswith("/static/"):
        h.setdefault("Cache-Control", "no-store")
    return resp


# ---------------------------------------------------------------- rate limits / audit
class Limiter:
    def __init__(self):
        self.hits: dict[str, deque] = {}

    def check(self, key: str, limit: int, window: float, record: bool = True) -> bool:
        """True = allowed. `record=False` only peeks (e.g. login: count failures, not attempts)."""
        now = time.time()
        q = self.hits.setdefault(key, deque())
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return False
        if record:
            q.append(now)
        if len(self.hits) > 20000:
            for k in [k for k, v in self.hits.items() if not v or now - v[-1] > 3600]:
                self.hits.pop(k, None)
        return True

    def add(self, key: str) -> None:
        self.hits.setdefault(key, deque()).append(time.time())


limiter = Limiter()


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def audit(request: Request | None, user_id: int | None, action: str, detail: str = "") -> None:
    from .db import SessionLocal
    try:
        with SessionLocal() as db:
            db.add(AuditLog(user_id=user_id, action=action[:48], detail=detail[:500],
                            ip=client_ip(request) if request else ""))
            db.commit()
            if secrets.randbelow(200) == 0:   # keep the table bounded
                cut = db.scalar(select(AuditLog.id).order_by(AuditLog.id.desc()).offset(20000).limit(1))
                if cut:
                    db.execute(delete(AuditLog).where(AuditLog.id <= cut))
                    db.commit()
    except Exception:
        logging.getLogger("audit").exception("audit write failed")


# ---------------------------------------------------------------- helpers
def get_setting(db: Session, key: str, default: str = "") -> str:
    s = db.get(AppSetting, key)
    return s.value if s else default


def put_setting(db: Session, key: str, value: str) -> None:
    s = db.get(AppSetting, key)
    if s:
        s.value = value
    else:
        db.add(AppSetting(key=key, value=value))
    db.commit()


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = new_csrf()
        request.session["csrf"] = tok
    return tok


def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    u = db.get(User, uid)
    now = int(time.time())
    if (not u or not u.is_active or request.session.get("ep", 0) != (u.session_epoch or 0)
            or now - int(request.session.get("seen", now)) > SESSION_IDLE):
        request.session.clear()
        return None
    if now - int(request.session.get("seen", 0)) > 300:   # sliding idle timeout, re-signed at most every 5 min
        request.session["seen"] = now
    return u


SESSION_IDLE = 3 * 86400        # log out after 3 days without activity (cookie itself expires after 14 days)


def start_session(request: Request, u: User) -> None:
    """Fresh session on every login (no fixation: the whole signed cookie is replaced) bound to the user's
    session epoch, so a password change or "log out everywhere" invalidates all older cookies."""
    request.session.clear()
    request.session.update(uid=u.id, csrf=new_csrf(), ep=u.session_epoch or 0, seen=int(time.time()))


class LoginRequired(Exception):
    pass


@app.exception_handler(LoginRequired)
async def _login_redirect(request: Request, exc: LoginRequired):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": T("未登录")}, status_code=401)
    return RedirectResponse("/login", status_code=303)


def require_user(user: User | None = Depends(current_user)) -> User:
    if not user:
        raise LoginRequired()
    return user


def require_admin(user: User = Depends(require_user)) -> User:
    if not user.is_admin:
        raise HTTPException(403, T("需要管理员权限"))
    return user


async def form_csrf(request: Request, *, status_code: int = 400):
    form = await request.form()
    if not csrf_ok(request.session.get("csrf"), form.get("csrf")):
        raise HTTPException(status_code, T("CSRF 校验失败，请刷新页面重试"))
    return form


def render(request: Request, name: str, user: User | None = None, **ctx):
    flash = request.session.pop("flash", None)
    return templates.TemplateResponse(request, name, {"user": user, "csrf": csrf_token(request), "flash": flash,
                                                      "csp_nonce": getattr(request.state, "csp_nonce", ""), **ctx})


def flash(request: Request, msg: str, kind: str = "ok"):
    request.session["flash"] = {"msg": msg, "kind": kind}


def redirect(url: str):
    return RedirectResponse(url, status_code=303)


DUMMY_HASH = hash_password(secrets.token_urlsafe(12))


# ---------------------------------------------------------------- auth
def _challenged_user(request, db):
    uid = request.session.get("totp_uid")
    if not uid:
        return None
    user = db.get(User, uid)
    if (user and user.is_active and user.totp_secret_enc and TO.now() <= request.session.get("totp_exp", 0)
            and user.session_epoch == request.session.get("totp_epoch")):
        return user
    request.session.clear()
    return None


def _complete_login(request, db, user):
    start_session(request, user)
    user.last_login_at, user.last_login_ip = utcnow(), client_ip(request)
    if not user.lang and request.cookies.get(LANG_COOKIE):
        user.lang = norm(request.cookies.get(LANG_COOKIE))
    db.commit()
    audit(request, user.id, "login")
    response = redirect("/")
    if user.lang:
        lang_cookie(response, user.lang)
    return response


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, user=Depends(current_user), db: Session = Depends(get_db)):
    if user:
        return redirect("/")
    if _challenged_user(request, db):
        return render(request, "login_totp.html")
    has_users = db.scalar(select(func.count(User.id))) > 0   # single-owner: the account is created with app.cli
    return render(request, "login.html", None, has_users=has_users)


@app.post("/login")
async def login(request: Request, db: Session = Depends(get_db)):
    form = await form_csrf(request)
    ip = client_ip(request)
    name = (form.get("username") or "").strip()[:64]
    if not limiter.check(f"lf-ip:{ip}", 10, 600, record=False) or not limiter.check(f"lf-u:{name.lower()}", 8, 900, record=False):
        flash(request, T("失败次数过多，请 15 分钟后再试"), "err")
        return redirect("/login")
    u = db.scalar(select(User).where(User.username == name))
    ok = check_password(form.get("password") or "", u.password_hash if u else DUMMY_HASH)  # same cost either way
    if not u or not ok or not u.is_active:
        limiter.add(f"lf-ip:{ip}")
        limiter.add(f"lf-u:{name.lower()}")
        audit(request, u.id if u else None, "login_fail", f"username={name}")
        flash(request, T("用户名或密码错误（或账号已被停用）"), "err")
        return redirect("/login")
    if u.totp_secret_enc:
        request.session.clear()
        request.session.update(totp_uid=u.id, totp_exp=TO.now() + TO.CHALLENGE_TTL,
                               totp_epoch=u.session_epoch, csrf=new_csrf())
        return redirect("/login")
    return _complete_login(request, db, u)


@app.post("/login/totp")
async def login_totp(request: Request, db: Session = Depends(get_db)):
    form = await form_csrf(request, status_code=403)
    user = _challenged_user(request, db)
    if not user:
        flash(request, T("二步验证请求已过期，请重新登录。"), "err")
        return redirect("/login")
    ip_gate, user_gate = f"totp-ip:{client_ip(request)}", f"totp-user:{user.id}"
    if not limiter.check(ip_gate, 10, 600, record=False) or not limiter.check(user_gate, 8, 900, record=False):
        flash(request, T("失败次数过多，请 15 分钟后再试"), "err")
        return redirect("/login")
    code = str(form.get("code") or "").strip()
    if not TO.consume(db, user, code, TO.now()):
        db.rollback()
        limiter.add(ip_gate)
        limiter.add(user_gate)
        audit(request, user.id, "totp_login_fail")
        flash(request, T("验证码无效、已过期或已使用。"), "err")
        return redirect("/login")
    return _complete_login(request, db, user)


@app.post("/lang")
async def set_language(request: Request, user=Depends(current_user), db: Session = Depends(get_db)):
    """Switch UI language (en | zh). Stored per user (User.lang) and in a cookie for the login page."""
    form = await form_csrf(request)
    lang = norm(form.get("lang"))
    if user:
        u = db.get(User, user.id)
        u.lang = lang
        db.commit()
    nxt = form.get("next") or "/"
    if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt:
        nxt = "/"
    resp = redirect(nxt)
    lang_cookie(resp, lang)
    return resp


@app.post("/logout")
async def logout(request: Request):
    await form_csrf(request)
    audit(request, request.session.get("uid"), "logout")
    request.session.clear()
    return redirect("/login")


# ---------------------------------------------------------------- account & security
def _available_ssh_keys(user_id, endpoint=None):
    with SessionLocal() as db:
        endpoints = ([endpoint] if endpoint else db.scalars(select(Credential.endpoint)
                     .where(Credential.user_id == user_id).order_by(Credential.endpoint)))
        snapshots = [(ep, (A.cache.snapshot(user_id, ep).get("data") or {}).get("sshKeys", []))
                     for ep in endpoints]
        return SK.read(db, user_id, snapshots)


def _pending_totp(request):
    if TO.now() <= request.session.get("pending_totp_exp", 0):
        return dec(request.session.get("pending_totp") or "")
    request.session.pop("pending_totp", None)
    request.session.pop("pending_totp_exp", None)
    return ""


@app.post("/account/totp/setup")
async def totp_setup(request: Request, user: User = Depends(require_user)):
    await form_csrf(request, status_code=403)
    if not user.totp_secret_enc:
        request.session["pending_totp"] = enc(TO.new_secret())
        request.session["pending_totp_exp"] = TO.now() + TO.CHALLENGE_TTL
    return redirect("/account#two-factor")


@app.post("/account/totp/confirm")
async def totp_confirm(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request, status_code=403)
    secret = _pending_totp(request)
    if not secret or user.totp_secret_enc:
        flash(request, T("二步验证设置已过期或已开启。"), "err")
        return redirect("/account#two-factor")
    if not limiter.check(f"totp-enroll:{user.id}", 8, 600):
        flash(request, T("尝试过于频繁，请稍后再试"), "err")
        return redirect("/account#two-factor")
    if not check_password(form.get("password") or "", user.password_hash):
        flash(request, T("当前密码不正确"), "err")
        return redirect("/account#two-factor")
    step = TO.matching_step(secret, str(form.get("code") or "").strip(), TO.now())
    if step is None:
        flash(request, T("验证码无效、已过期或已使用。"), "err")
        return redirect("/account#two-factor")
    codes = TO.recovery_codes()
    saved = db.execute(update(User).where(User.id == user.id, User.totp_secret_enc == "",
        User.session_epoch == user.session_epoch, User.is_active.is_(True)).values(
        totp_secret_enc=enc(secret), totp_recovery_hashes=json.dumps([TO.recovery_hash(code) for code in codes]),
        totp_last_step=step, session_epoch=user.session_epoch + 1))
    if not saved.rowcount:
        flash(request, T("账号安全设置已改变，请重新登录。"), "err")
        return redirect("/account")
    db.commit()
    db.refresh(user)
    start_session(request, user)
    audit(request, user.id, "totp_enabled")
    return render(request, "totp_recovery.html", user, recovery_codes=codes)


@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    logs = list(db.scalars(select(AuditLog).where(AuditLog.user_id == user.id).order_by(AuditLog.id.desc()).limit(50)))
    pending = "" if user.totp_secret_enc else _pending_totp(request)
    url = TO.uri(user.username, pending) if pending else ""
    return render(request, "account.html", user, logs=logs, ACTION_CN=ACTION_CN, keys=_available_ssh_keys(user.id),
                  totp_enabled=bool(user.totp_secret_enc), totp_qr=Markup(qr_svg.render(url)) if url else "",
                  totp_secret=" ".join(pending[i:i + 4] for i in range(0, len(pending), 4)))


@app.post("/account/ssh-keys")
async def ssh_key_add(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request, status_code=403)
    label = str(form.get("label") or "").strip()
    if not label or len(label) > 64 or not label.isprintable():
        raise HTTPException(400, T("公钥标签须为 1 至 64 个可显示字符。"))
    try:
        public, kind, fingerprint = SK.parse_openssh_pubkey(form.get("public_key"))
    except ValueError:
        raise HTTPException(400, T("请输入单行 OpenSSH 公钥。")) from None
    try:
        stored = SK.store(db, user.id, label, public, kind, fingerprint)
        db.commit()
    except IntegrityError:
        db.rollback()
        flash(request, T("这把 SSH 公钥已在保险箱中。"), "err")
    else:
        if stored:
            audit(request, user.id, "ssh_key_add", fingerprint)
            flash(request, T("SSH 公钥已保存"))
        else:
            flash(request, T("保险箱最多保存 20 把 SSH 公钥。"), "err")
    return redirect("/account#ssh-keys")


@app.post("/account/ssh-keys/{key_id}/delete")
async def ssh_key_delete(key_id: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    await form_csrf(request, status_code=403)
    row = db.scalar(select(UserSshKey).where(UserSshKey.id == key_id, UserSshKey.user_id == user.id))
    if row is None:
        raise HTTPException(404)
    fingerprint = row.fingerprint
    db.delete(row)
    db.commit()
    audit(request, user.id, "ssh_key_delete", fingerprint)
    flash(request, T("SSH 公钥已删除"))
    return redirect("/account#ssh-keys")


@app.post("/account/password")
async def account_password(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request)
    if not limiter.check(f"pw:{user.id}", 5, 900):
        flash(request, T("尝试过于频繁，请稍后再试"), "err")
        return redirect("/account")
    if not check_password(form.get("old") or "", user.password_hash):
        audit(request, user.id, "password_fail")
        flash(request, T("当前密码不正确"), "err")
        return redirect("/account")
    pw = form.get("new") or ""
    problem = password_problem(pw, user.username)
    if problem or pw != (form.get("new2") or ""):
        flash(request, problem or T("两次输入的新密码不一致"), "err")
        return redirect("/account")
    user.password_hash = hash_password(pw)
    user.session_epoch = (user.session_epoch or 0) + 1
    db.commit()
    start_session(request, user)
    audit(request, user.id, "password_change")
    flash(request, T("密码已修改，其他设备上的登录已全部失效"))
    return redirect("/account")


@app.post("/account/logout-all")
async def account_logout_all(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    await form_csrf(request)
    user.session_epoch = (user.session_epoch or 0) + 1
    db.commit()
    audit(request, user.id, "logout_all")
    request.session.clear()
    flash(request, T("已退出所有设备，请重新登录"))
    return redirect("/login")


ACTION_CN = TDict({"login": "登录", "login_fail": "登录失败", "logout": "退出登录", "logout_all": "退出所有设备", "register": "注册", "owner_created": "创建所有者（命令行）",
             "password_reset": "重置密码（命令行）",
             "password_change": "修改密码", "password_fail": "修改密码失败（旧密码错误）", "keys_save": "保存 OVH 密钥",
             "keys_delete": "删除 OVH 密钥", "keys_verify": "验证 OVH 密钥", "ck_request": "申请 Consumer Key",
             "notify_save": "修改通知设置", "task_create": "新建任务", "task_update": "修改任务", "task_delete": "删除任务",
             "task_start": "启动任务", "task_stop": "停止任务", "task_clone": "复制任务", "admin_user": "管理员启用/停用用户",
             "admin_settings": "管理员修改设置", "order_check": "手动检查订单交付", "server_boot": "修改服务器启动方式",
             "server_reboot": "请求重启服务器", "server_install": "请求重装 Debian", "server_action_unknown": "服务器操作结果未知"})
templates.env.globals["ACTION_CN"] = ACTION_CN


# ---------------------------------------------------------------- human-readable plan / addon names
def nice_plans(t: Task) -> list[dict]:
    """task_plans + model name, CPU and readable RAM/disk/bandwidth (cached catalog only; raw code fallback)."""
    try:
        cfg = json.loads(t.plan_configs or "{}")
    except Exception:
        cfg = {}
    out = []
    for p in task_plans(t):
        ctype = p.get("type") or (cfg.get(p["planCode"]) or {}).get("type") or t.catalog_type
        info = LB.plan_info(t.endpoint, t.subsidiary, p["planCode"], ctype)
        name = info["name"] if info["known"] else (p.get("label") or p["planCode"])
        out.append({**p, "name": name, "cpu": info["cpu"], "cores": info["cores"], "effectiveCap": plan_price_cap(t, p),
                    "title": name + (f" · {info['cpu']}" if info["cpu"] else ""),
                    "memL": LB.ram_label(p["memory"]), "stoL": LB.disk_label(p["storage"]),
                    "bwL": LB.bw_label(p["bandwidth"]),
                    # per-item datacenters (v1.9); legacy rows fall back to the task-wide list
                    "dcL": " → ".join(E.dc_label(d) for d in (p["dcs"] if p.get("dcs") is not None else
                                                              [d for d in (t.datacenters or "").split(",") if d]))})
    return out


def order_plan(o) -> dict:
    """Model name/CPU and readable config for an order row (uses the task's region when known)."""
    info = LB.plan_info(getattr(o, "endpoint", None) or "ovh-eu", getattr(o, "subsidiary", None) or "IE", o.plan_code or "")
    return {"name": info["name"] if info["known"] else (o.plan_code or ""), "cpu": info["cpu"], "known": info["known"],
            "memL": LB.ram_label(o.memory or ""), "stoL": LB.disk_label(o.storage or "")}


templates.env.globals.update(addon_label=LB.addon_label, ram_label=LB.ram_label, disk_label=LB.disk_label,
                             bw_label=LB.bw_label, order_plan=order_plan)


# ---------------------------------------------------------------- dashboard
def task_view(t: Task) -> dict:
    st = manager.state(t.id)
    return {"t": t, "live": st, "running": st is not None, "plans": nice_plans(t)}


def account_ctx(db: Session, user: User) -> tuple[list[str], dict]:
    """Endpoints with complete saved keys (for the read-only account views) + re-authorize links."""
    eps = [c.endpoint for c in db.scalars(select(Credential).where(Credential.user_id == user.id))
           if c.endpoint in E.ENDPOINTS and c.app_key_enc and c.app_secret_enc and c.consumer_key_enc]
    eps.sort(key=list(E.ENDPOINTS).index)
    guide = {ep: {"name": E.ENDPOINT_HELP[ep][0], "token": E.create_token_url(ep)} for ep in eps}
    return eps, guide


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    tasks = list(db.scalars(select(Task).where(Task.user_id == user.id).order_by(Task.id.desc())))
    creds = {c.endpoint for c in db.scalars(select(Credential).where(Credential.user_id == user.id))
             if c.consumer_key_enc}
    orders = list(db.scalars(select(Order).where(Order.user_id == user.id).order_by(Order.id.desc()).limit(10)))
    views = [task_view(t) for t in tasks]
    n_orders = db.scalar(select(func.count(Order.id)).where(Order.user_id == user.id, Order.kind == "order")) or 0
    n_prev = db.scalar(select(func.count(Order.id)).where(Order.user_id == user.id, Order.kind == "preview")) or 0
    stats = {"running": sum(1 for v in views if v["running"]), "total": len(views),
             "hits": sum(1 for v in views if v["live"] and v["live"].get("in_stock")),
             "orders": n_orders, "previews": n_prev, "feeds": len(hub.feeds), "requests": hub.requests}
    ns = db.get(NotifySetting, user.id)
    has_notify = bool(ns and ((ns.telegram_token_enc and ns.telegram_chat_id) or ns.webhook_url_enc))
    eps, guide = account_ctx(db, user)
    return render(request, "dashboard.html", user, tasks=views, creds=creds, orders=orders, stats=stats, has_notify=has_notify,
                  account_eps=eps, guide=guide)


@app.get("/api/tasks/status")
def api_status(user: User = Depends(require_user), db: Session = Depends(get_db)):
    out = []
    for t in db.scalars(select(Task).where(Task.user_id == user.id)):
        st = manager.state(t.id) or {}
        out.append({"id": t.id, "status": t.status, "status_cn": STATUS_CN.get(t.status, t.status),
                    "status_text": t.status_text, "running": t.id in manager.runners, "orders_done": t.orders_done,
                    "polls": st.get("polls", 0), "last_poll": localtime(st.get("last_poll")) if st.get("last_poll") else "-",
                    "in_stock": st.get("in_stock", False), "last_ms": st.get("last_ms", 0)})
    return out


# ---------------------------------------------------------------- OVH keys
@app.get("/keys", response_class=HTMLResponse)
def keys_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    rows = {c.endpoint: c for c in db.scalars(select(Credential).where(Credential.user_id == user.id))}
    view = {}
    for ep in E.ENDPOINTS:
        c = rows.get(ep)
        view[ep] = None if not c else {
            "app_key": mask(dec(c.app_key_enc)), "app_secret": T("已保存（隐藏）") if c.app_secret_enc else "",
            "consumer_key": mask(dec(c.consumer_key_enc)), "pending": bool(c.pending_ck_enc),
            "nichandle": c.nichandle, "verified_at": c.verified_at}
    pending_url = request.session.get("ck_validation_url")
    guide = {ep: {"name": E.ENDPOINT_HELP[ep][0], "who": E.ENDPOINT_HELP[ep][1], "token": E.create_token_url(ep),
                  "app": E.create_app_url(ep)} for ep in E.ENDPOINTS}
    return render(request, "keys.html", user, creds=view, pending_url=pending_url, guide=guide,
                  rules=E.ACCESS_RULES, pending_ep=request.session.get("ck_endpoint"))


@app.get("/api/keys")
def api_keys(user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Masked view only. Secrets are never returned after saving."""
    return [{"endpoint": c.endpoint, "app_key": mask(dec(c.app_key_enc)),
             "app_secret": "********" if c.app_secret_enc else "", "consumer_key": mask(dec(c.consumer_key_enc)),
             "nichandle": c.nichandle} for c in db.scalars(select(Credential).where(Credential.user_id == user.id))]


def _get_cred(db, user, ep, create=False) -> Credential | None:
    c = db.scalar(select(Credential).where(Credential.user_id == user.id, Credential.endpoint == ep))
    if not c and create:
        c = Credential(user_id=user.id, endpoint=ep)
        db.add(c)
    return c


@app.post("/keys/save")
async def keys_save(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request)
    ep = form.get("endpoint")
    if ep not in E.ENDPOINTS:
        raise HTTPException(400)
    c = _get_cred(db, user, ep, create=True)
    ak, asec, ck = (form.get(k, "").strip() for k in ("app_key", "app_secret", "consumer_key"))
    if ak:
        c.app_key_enc = enc(ak)
    if asec:
        c.app_secret_enc = enc(asec)
    if ck:
        c.consumer_key_enc, c.pending_ck_enc, c.verified_at, c.nichandle = enc(ck), "", None, ""
    db.commit()
    A.cache.drop_user(user.id)
    audit(request, user.id, "keys_save", ep)
    flash(request, T("{0} 密钥已加密保存（留空的字段保持不变）", ep))
    return redirect("/keys")


@app.post("/keys/ck-request")
async def keys_ck_request(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Generate a consumer key: POST /auth/credential with the needed access rules."""
    form = await form_csrf(request)
    ep = form.get("endpoint")
    if ep not in E.ENDPOINTS:
        raise HTTPException(400)
    if not limiter.check(f"ck:{user.id}", 10, 600):
        flash(request, T("申请过于频繁，请 10 分钟后再试"), "err")
        return redirect("/keys")
    audit(request, user.id, "ck_request", ep)
    c = _get_cred(db, user, ep, create=True)
    ak, asec = (form.get("app_key") or "").strip(), (form.get("app_secret") or "").strip()
    if ak:
        c.app_key_enc = enc(ak)
    if asec:
        c.app_secret_enc = enc(asec)
    db.commit()
    ak, asec = dec(c.app_key_enc), dec(c.app_secret_enc)
    if not ak or not asec:
        flash(request, T("请先填写 Application Key 和 Application Secret"), "err")
        return redirect("/keys")
    try:
        res = await asyncio.to_thread(E.request_consumer_key, ep, ak, asec, str(request.url_for("keys_page")))
    except Exception as e:
        flash(request, T("OVH 拒绝了申请: {0}: {1}", type(e).__name__, e), "err")
        return redirect("/keys")
    c.pending_ck_enc = enc(res["consumerKey"])
    db.commit()
    request.session["ck_validation_url"] = res.get("validationUrl")
    request.session["ck_endpoint"] = ep
    flash(request, T("已向 OVH 申请 Consumer Key。请点击下方链接登录 OVH 并授权，然后回来点「我已授权，验证并保存」。"))
    return redirect("/keys")


@app.post("/keys/verify")
async def keys_verify(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request)
    ep = form.get("endpoint")
    c = _get_cred(db, user, ep)
    if not c:
        flash(request, T("没有这个区域的密钥"), "err")
        return redirect("/keys")
    ck = dec(c.pending_ck_enc) or dec(c.consumer_key_enc)
    try:
        client = E.make_client(ep, dec(c.app_key_enc), dec(c.app_secret_enc), ck, timeout=(5, 20))
        info = await asyncio.to_thread(E.account_info, client)
    except Exception as e:
        flash(request, T("验证失败（如刚申请，请确认已在 OVH 页面授权）: {0}: {1}", type(e).__name__, e), "err")
        return redirect("/keys")
    c.consumer_key_enc, c.pending_ck_enc = enc(ck), ""
    c.nichandle, c.verified_at = info.get("nichandle") or "", utcnow()
    db.commit()
    A.cache.drop_user(user.id)
    audit(request, user.id, "keys_verify", ep)
    request.session.pop("ck_validation_url", None)
    pm = info.get("default_payment")
    flash(request, T("验证成功：账号 {0}（子公司 {1}，币种 {2}）", info.get('nichandle'), info.get('subsidiary'), info.get('currency'))
                   + (T("，默认支付方式 {0}", A.PAY_CN.get(pm, pm)) if pm else T("。注意：没有默认支付方式，自动扣款会失败，请先在 OVH 控制台绑定")))
    return redirect("/keys")


@app.post("/keys/delete")
async def keys_delete(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request)
    c = _get_cred(db, user, form.get("endpoint"))
    if c:
        db.delete(c)
        db.commit()
        audit(request, user.id, "keys_delete", c.endpoint)
    A.cache.drop_user(user.id)
    flash(request, T("已删除该区域的密钥"))
    return redirect("/keys")


# ---------------------------------------------------------------- notifications
@app.get("/telegram/share/{token}", response_class=Response)
def telegram_share_download(token: str, request: Request):
    if not limiter.check(f"telegram_share:{client_ip(request)}", 60, 60):
        raise HTTPException(429, T("请求过于频繁"))
    shared = TD.load(token)
    if not shared:
        raise HTTPException(404, T("图片下载链接无效或已过期。"))
    card, language = shared
    try:
        from .telegram_export import render_png
        with lang_scope(language):
            image = render_png(card)
    except (ImportError, OSError):
        raise HTTPException(503, T("暂时无法生成 PNG，请下载 Telegram 消息中的图片附件。")) from None
    return Response(image, media_type="image/png", headers={
        "Content-Disposition": 'attachment; filename="server-config.png"',
        "Cache-Control": "private, no-store",
        "Referrer-Policy": "no-referrer",
    })


@app.get("/notify", response_class=HTMLResponse)
def notify_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    ns = db.get(NotifySetting, user.id)
    view = {"tg_token": mask(dec(ns.telegram_token_enc)) if ns else "", "tg_chat": ns.telegram_chat_id if ns else "",
            "webhook": _mask_url(dec(ns.webhook_url_enc)) if ns else "",
            "cats": {k: (getattr(ns, f"notify_{k}") if ns else True) for k in CATEGORIES},
            "debounce": (ns.stock_debounce if ns and ns.stock_debounce is not None else 600) // 60,
            "lang": (ns.lang or "") if ns else "", "order_watch": OW.settings(db, user.id),
            "service_watch": SW.settings(db, user.id),
            "webhook_format": (ns.webhook_format or "generic") if ns else "generic",
            "webhook_secret_set": bool(ns and ns.webhook_secret_enc),
            "quiet_enabled": bool(ns and ns.quiet_enabled), "quiet_start": ns.quiet_start if ns else "00:30",
            "quiet_end": ns.quiet_end if ns else "07:30"}
    return render(request, "notify.html", user, n=view, CATEGORIES=CATEGORIES, CATEGORY_HELP=CATEGORY_HELP,
                  WEBHOOK_FORMATS=WEBHOOK_FORMATS)


def _mask_url(u: str) -> str:
    if not u:
        return ""
    p = urlsplit(u)
    return f"{p.scheme}://{p.hostname}{'/…' if p.path not in ('', '/') or p.query else ''}"


@app.post("/notify/save")
async def notify_save(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request)
    ns = db.get(NotifySetting, user.id) or NotifySetting(user_id=user.id)
    db.add(ns)
    current_format = ns.webhook_format or "generic"
    adapter = form.get("webhook_format", current_format)
    secret = (form.get("webhook_secret") or "").strip()
    if adapter not in WEBHOOK_FORMATS:
        flash(request, T("请选择有效的 Webhook 格式。"), "err")
        return redirect("/notify")
    if secret and (adapter not in ("feishu", "ntfy") or len(secret) > 1024 or not secret.isprintable()):
        flash(request, T("Webhook 密钥无效，请检查格式和内容。"), "err")
        return redirect("/notify")
    if form.get("quiet_present") == "1":
        quiet_start, quiet_end = form.get("quiet_start"), form.get("quiet_end")
        if not valid_clock_time(quiet_start) or not valid_clock_time(quiet_end):
            flash(request, T("免打扰时间须为有效的 24 小时制时间。"), "err")
            return redirect("/notify")
        ns.quiet_enabled = bool(form.get("quiet_enabled"))
        ns.quiet_start, ns.quiet_end = quiet_start, quiet_end
    tok, hook = (form.get("tg_token") or "").strip(), (form.get("webhook") or "").strip()
    if tok:
        if not re.fullmatch(r"\d{5,16}:[\w-]{20,80}", tok):
            flash(request, T("Telegram Bot Token 格式不对（应形如 123456:ABC-DEF…）"), "err")
            return redirect("/notify")
        ns.telegram_token_enc = enc(tok)
    previous_hook = dec(ns.webhook_url_enc)
    if hook:
        err = await asyncio.to_thread(check_url, hook)
        if err or len(hook) > 1000:
            flash(request, T("Webhook 地址不可用：{0}（只允许公网 http(s) 地址）", err or T("太长")), "err")
            return redirect("/notify")
        ns.webhook_url_enc = enc(hook)
    effective_hook = hook or previous_hook
    if adapter == "ntfy" and effective_hook and not form.get("clear_hook"):
        try:
            ntfy_destination(effective_hook)
        except ValueError:
            flash(request, T("ntfy 地址必须包含有效的主题。"), "err")
            return redirect("/notify")
    ns.webhook_format = adapter
    if adapter != current_format or form.get("clear_webhook_secret") or (
        hook and urlsplit(hook)[:2] != urlsplit(previous_hook)[:2]
    ):
        ns.webhook_secret_enc = ""
    if secret:
        ns.webhook_secret_enc = enc(secret)
    if form.get("clear_tg"):
        ns.telegram_token_enc = ""
    if form.get("clear_hook"):
        ns.webhook_url_enc = ns.webhook_secret_enc = ""
    chat = (form.get("tg_chat") or "").strip()
    if chat and not re.fullmatch(r"-?\d{1,20}|@[A-Za-z0-9_]{5,32}", chat):
        flash(request, T("Chat ID 应为数字（群组为负数）或 @频道名"), "err")
        return redirect("/notify")
    ns.telegram_chat_id = chat
    for k in CATEGORIES:
        setattr(ns, f"notify_{k}", bool(form.get(f"cat_{k}")))
    ns.stock_debounce = min(1440, max(0, _f(form, "debounce", int, 10))) * 60
    ns.lang = form.get("nlang") if form.get("nlang") in ("en", "zh") else ""
    if form.get("order_watch_present") == "1":
        OW.save_settings(db, user.id, bool(form.get("order_watch_enabled")), bool(form.get("order_watch_expired")))
    if form.get("service_watch_present") == "1":
        SW.save_settings(db, user.id, bool(form.get("service_watch_Due")), bool(form.get("service_watch_health")))
    db.commit()
    audit(request, user.id, "notify_save")
    flash(request, T("通知设置已保存"))
    return redirect("/notify")


@app.post("/notify/test")
async def notify_test(request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    cat = form.get("category") if form.get("category") in CATEGORIES else "system"
    if not limiter.check(f"nt:{user.id}", 6, 60):
        flash(request, T("测试发送过于频繁，请 1 分钟后再试"), "err")
        return redirect("/notify")
    errs = await asyncio.to_thread(notify_send_test, user.id, cat)
    flash(request, (T("「{0}」测试发送失败: ", CATEGORIES[cat]) + "; ".join(errs)) if errs
          else T("已发送「{0}」测试消息（如未收到，请检查 Token / Chat ID / Webhook）", CATEGORIES[cat]), "err" if errs else "ok")
    return redirect("/notify")


# ---------------------------------------------------------------- catalog API
@app.get("/api/catalog")
async def api_catalog(endpoint: str = "ovh-eu", subsidiary: str = "IE", type: str = "all", q: str = "",
                      refresh: int = 0, user: User = Depends(require_user)):
    # Advance/Scale plans are listed in BOTH public catalogs. Live probe: both cart endpoints accept them,
    # but only /baremetalServers exposes their full option set, so the bare-metal entry wins.
    types = ["baremetalServers", "eco"] if type == "all" else [type]
    out, cur, count, seen = [], "EUR", 0, set()
    for ct in types:
        try:
            cat = await asyncio.to_thread(get_catalog, endpoint, subsidiary, ct, bool(refresh))
        except Exception as e:
            return JSONResponse({"error": f"{ct}: {e.__class__.__name__}: {e}"}, status_code=502)
        cur = cat.get("currency")
        for p in plan_summaries(cat, q):
            if p["planCode"] in seen:
                continue
            seen.add(p["planCode"])
            count += 1
            p["type"] = ct
            p["typeLabel"] = "Eco" if ct == "eco" else "Bare Metal"
            out.append(p)
    out.sort(key=lambda x: (x["name"].split(" |")[0], x["planCode"]))
    return {"currency": cur, "count": count, "plans": out}


@app.get("/api/plan")
async def api_plan(endpoint: str, subsidiary: str, type: str, plan: str,
                   user: User = Depends(require_user), db: Session = Depends(get_db)):
    cat = await asyncio.to_thread(get_catalog, endpoint, subsidiary, type)
    d = plan_detail(cat, plan)
    if not d:
        return JSONResponse({"error": T("目录中没有该 planCode")}, status_code=404)
    d["restockMedianSec"] = RH.summarize(RH.plan_history(db, user.id, endpoint, plan), TZ)["median_sec"]
    return d


@app.get("/api/availability")
async def api_availability(endpoint: str, plan: str, user: User = Depends(require_user)):
    if endpoint not in E.ENDPOINTS or not re.fullmatch(r"[\w.\-]{2,80}", plan):
        raise HTTPException(400)
    data = await fetch_once(endpoint, plan)
    rows = E.live_stock(plan, None, data)
    return {"plan": plan, "configs": len(data),
            "in_stock": [{"memory": r["memory"], "storage": r["storage"], "datacenters": r["datacenters"]} for r in rows]}


def _prelisting_candidates(inventory, listed, term):
    candidates = {}
    for row in inventory:
        if not isinstance(row, dict):
            continue
        code, memory, storage = (row.get(key) or "" for key in ("planCode", "memory", "storage"))
        if not all(isinstance(x, str) for x in (code, memory, storage)):
            continue
        if code in listed or not re.fullmatch(r"[A-Za-z0-9_.-]{2,80}", code) or term not in f"{code} {memory} {storage}".lower():
            continue
        if len(memory) > 120 or len(storage) > 160:
            continue
        if not memory and not storage:
            continue
        for info in row.get("datacenters") or []:
            if not isinstance(info, dict):
                continue
            dc, status = info.get("datacenter"), info.get("availability")
            if isinstance(dc, str) and DC_RE.fullmatch(dc) and (status == "comingSoon" or E.stock_available(status)):
                candidates.setdefault((code, memory, storage), set()).add(dc)
    return [{"planCode": code, "memory": memory, "storage": storage, "ram": E.short_ram(memory),
             "disk": E.short_disk(storage), "dcs": sorted(dcs)} for (code, memory, storage), dcs in sorted(candidates.items())][:100]


@app.get("/api/prelisting")
async def prelisting(endpoint: str, subsidiary: str, q: str = "", user: User = Depends(require_user)):
    if endpoint not in E.ENDPOINTS or not re.fullmatch(r"[A-Z]{2,6}", subsidiary) or len(q) > 120:
        raise HTTPException(400)
    if not limiter.check(f"prelisting:{user.id}:{endpoint}", 5, 60):
        raise HTTPException(429, T("请求过于频繁"))
    try:
        raw, *catalogs = await asyncio.gather(public_inventory(endpoint),
            *(asyncio.to_thread(get_catalog, endpoint, subsidiary, family) for family in E.CATALOG_TYPES))
    except Exception:
        raise HTTPException(502, T("暂时无法核对待上架型号。")) from None
    if any(not catalog.get("plans") for catalog in catalogs):
        raise HTTPException(502, T("暂时无法核对待上架型号。"))
    listed = {code for catalog in catalogs for code in catalog["plans"]}
    return {"rows": _prelisting_candidates(raw, listed, q.strip().lower())}


# ---------------------------------------------------------------- live stock (public availability, shared cache)
AV_RANK = {"1H-high": 0, "1H-low": 1, "24H": 2, "72H": 3, "240H": 4, "480H": 5, "720H": 6, "1440H": 7, "comingSoon": 8,
           "unknown": 9, "unavailable": 10}


# VAT applied by OVH per subsidiary (for the first-invoice estimate only; the cap check always uses OVH's preview)
VAT_GUESS = P.VAT


async def _stock_rows(endpoint: str, subsidiary: str, items: list[tuple[str, str]]) -> dict:
    """items = [(planCode, catalog_type)]. Registers viewer subscriptions; never polls OVH directly."""
    rows, feeds_info = [], []
    cats = {}
    for pc, ct in items:
        if ct not in cats:
            try:
                cats[ct] = await asyncio.to_thread(get_catalog, endpoint, subsidiary, ct)
            except Exception:
                cats[ct] = None
        feed = hub.watch(endpoint, pc)
        cat = cats[ct]
        plan_obj = cat["plans"].get(pc) if cat else None
        sym = cur_symbol(cat.get("currency", "EUR")) if cat else ""
        name = (plan_obj or {}).get("invoiceName", pc).split(" |")[0]
        cpu = ((plan_obj or {}).get("invoiceName", "").split(" | ") + [""])[1]
        feeds_info.append({"plan": pc, "name": name, "updated": localtime(feed.last_ok) if feed.last_ok else None, "updatedTs": feed.last_ok or None,
                           "error": feed.error, "interval": feed.interval(), "loading": feed.data is None})
        base_mo, base_setup = E.monthly_and_setup(plan_obj) if plan_obj else (None, None)
        def_bw = LB.bw_label(E.default_addons(plan_obj).get("bandwidth", "")) if plan_obj else ""
        for e in feed.data or []:
            if e.get("planCode") and e.get("planCode") != pc:
                continue
            mem, sto = e.get("memory") or "", e.get("storage") or ""
            price = first = setup_val = None
            if plan_obj and base_mo is not None:
                price, setup = base_mo, base_setup or 0.0
                for fam, want in (("memory", mem), ("storage", sto)):
                    code = E.addon_code(plan_obj, fam, want, synthesize=False)
                    a = cat["addons"].get(code or "")
                    if a:
                        mo_a, set_a = E.monthly_and_setup(a)
                        price += mo_a or 0.0
                        setup += set_a or 0.0
                setup_val = round(setup, 2)
                # what OVH bills on the first invoice (checked live against /order/cart/{id}/summary: RISE-1 IE = 140.20)
                first = round((price + setup) * VAT_GUESS.get(subsidiary.upper(), 1.0), 2)
            is_def = E.is_default_config(plan_obj, mem, sto) if plan_obj else False
            can, why = E.orderable(plan_obj, mem, sto)
            if not can:
                price = first = setup_val = None   # no such addon: OVH has no price for this variant
            for d in e.get("datacenters") or []:
                av = "unknown" if feed.error else (d.get("availability") or "unknown")
                rows.append({"name": name, "cpu": cpu, "plan": pc, "type": ct, "dc": d.get("datacenter"),
                             "dcLabel": E.dc_label(d.get("datacenter") or ""), "memory": mem, "storage": sto,
                             "ram": E.short_ram(mem), "disk": E.short_disk(sto), "bandwidth": def_bw, "default": is_def,
                             "availability": av, "inStock": E.stock_available(av), "rank": AV_RANK.get(av, 6),
                             "price": round(price, 2) if price is not None else None, "setup": setup_val,
                             "first": first, "currency": sym,
                             "orderable": can, "why": why})
    rows.sort(key=lambda r: (not r["inStock"], r["rank"], r["plan"], r["price"] or 0, r["dc"]))
    code = next((c.get("currency") for c in cats.values() if c), "EUR")
    fx = await asyncio.to_thread(FX.rate, code)
    return {"rows": rows, "feeds": feeds_info, "now": localtime(time.time()), "nowTs": time.time(), "requests": hub.requests,
            "fx": _fx_view(fx)}


def _fx_view(fx: dict) -> dict:
    return {"base": fx["base"], "rate": fx["rate"], "source": fx["source"], "live": fx["live"],
            "fetched": localtime(fx["fetched"]) if fx.get("fetched") else None,
            "fetchedIso": dt.datetime.fromtimestamp(fx["fetched"], dt.timezone.utc).isoformat() if fx.get("fetched") else None}


@app.get("/api/price")
async def api_price(endpoint: str, subsidiary: str = "IE", plans: str = "[]", duration: str = "P1M",
                    pricing_mode: str = "default", extras: str = "", user: User = Depends(require_user)):
    """Live price breakdown for the task form: [{planCode,type,memory,storage,bandwidth}] -> monthly / setup /
    VAT / first invoice per plan, plus the CNY conversion."""
    if endpoint not in E.ENDPOINTS:
        raise HTTPException(400)
    sub = re.sub(r"[^A-Z]", "", subsidiary.upper())[:6] or "IE"
    if not limiter.check(f"price:{user.id}", 240, 60):
        return JSONResponse({"error": T("请求过于频繁")}, status_code=429)
    try:
        items = json.loads(plans)[:20]
        if not (isinstance(items, list) and all(isinstance(x, dict) for x in items)):
            raise ValueError("plans")
    except Exception:
        raise HTTPException(400)
    ex = [x for x in extras.split(",") if re.fullmatch(r"[\w.\-]{2,120}", x)]
    out, cur = [], "EUR"
    for it in items:
        pc = str(it.get("planCode") or "")
        ct = it.get("type") if it.get("type") in E.CATALOG_TYPES else "eco"
        if not re.fullmatch(r"[\w.\-]{2,80}", pc):
            continue
        try:
            cat = await asyncio.to_thread(get_catalog, endpoint, sub, ct)
        except Exception as e:
            out.append({"planCode": pc, "error": T("目录加载失败: {0}", type(e).__name__)})
            continue
        cur = cat.get("currency", "EUR")
        b = P.breakdown(cat, pc, str(it.get("memory") or "")[:120], str(it.get("storage") or "")[:160],
                        str(it.get("bandwidth") or "")[:120], ex if len(items) == 1 else [], duration, pricing_mode, sub)
        out.append(b or {"planCode": pc, "error": T("目录中没有该型号的价格")})
    fx = await asyncio.to_thread(FX.rate, cur)
    return {"currency": cur, "vatRate": P.vat_for(sub), "subsidiary": sub, "plans": out, "fx": _fx_view(fx)}


def _mine(db: Session, user: User) -> list[dict]:
    """Models used in the owner's tasks (the 「导入我的任务型号」 button of the live-stock browser)."""
    mine = []
    for t in db.scalars(select(Task).where(Task.user_id == user.id)):
        for p in _plans_with_type(t):
            if not any(m["planCode"] == p["planCode"] and m["endpoint"] == t.endpoint for m in mine):
                mine.append({"planCode": p["planCode"], "type": p["type"], "label": p["label"] or p["planCode"],
                             "endpoint": t.endpoint, "subsidiary": t.subsidiary})
    return mine


@app.get("/stock", response_class=HTMLResponse)
def stock_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    return render(request, "stock.html", user, mine=_mine(db, user))


@app.get("/api/stock")
async def api_stock(endpoint: str = "ovh-eu", subsidiary: str = "IE", plans: str = "",
                    user: User = Depends(require_user)):
    if endpoint not in E.ENDPOINTS:
        raise HTTPException(400)
    items = []
    for part in plans.split(",")[:30]:
        pc, _, ct = part.partition(":")
        if re.fullmatch(r"[\w.\-]{2,80}", pc):
            items.append((pc, ct if ct in E.CATALOG_TYPES else "eco"))
    try:
        return await _stock_rows(endpoint, re.sub(r"[^A-Z]", "", subsidiary.upper())[:6] or "IE", items)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=429)


@app.get("/api/stock/mine")
async def api_stock_mine(user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Dashboard widget: in-stock rows for every plan in the user's tasks."""
    groups: dict[tuple, list] = {}
    for t in db.scalars(select(Task).where(Task.user_id == user.id)):
        for p in _plans_with_type(t):
            lst = groups.setdefault((t.endpoint, t.subsidiary), [])
            if (p["planCode"], p["type"]) not in lst:
                lst.append((p["planCode"], p["type"]))
    rows, feeds = [], []
    for (ep, sub), items in groups.items():
        r = await _stock_rows(ep, sub, items[:30])
        for x in r["rows"]:
            cur_code = FX.currency_for(sub, symbol=x.get("currency"))
            x["endpoint"] = ep
            x["subsidiary"] = sub
            x["cny"] = FX.cny(x.get("price"), cur_code) if x["inStock"] else ""
            x["firstCny"] = FX.cny(x.get("first"), cur_code) if x["inStock"] and x.get("first") is not None else ""
        rows += [x for x in r["rows"] if x["inStock"]]
        feeds += r["feeds"]
    rows.sort(key=lambda r: (r["rank"], r["plan"], r["price"] or 0))
    return {"rows": rows[:200], "feeds": feeds, "now": localtime(time.time()), "nowTs": time.time()}


# Plans the map shows when the owner has no task yet (RISE-1 / ADVANCE-1 in ovh-eu, the most watched models).
MAP_DEMO = [("ovh-eu", "IE", "24rise01-v2", "eco"), ("ovh-eu", "IE", "24adv01-v3", "baremetalServers")]


def _map_scope(db: Session, user: User) -> tuple[str, dict]:
    """Which plans the datacenter map aggregates: the owner's task plans (running tasks first) -> plans the shared
    poller is already watching (e.g. the 实时库存 page) -> MAP_DEMO. Returns (scope kind, {(ep, sub): [(plan, type)]})."""
    groups: dict[tuple, list] = {}
    tasks = sorted(db.scalars(select(Task).where(Task.user_id == user.id)), key=lambda t: (t.id not in manager.runners, -t.id))
    for t in tasks:
        for p in _plans_with_type(t):
            lst = groups.setdefault((t.endpoint, t.subsidiary), [])
            if (p["planCode"], p["type"]) not in lst:
                lst.append((p["planCode"], p["type"]))
    if groups:
        return "tasks", groups
    for (ep, pc), f in list(hub.feeds.items()):
        if f.data is not None and ep in E.ENDPOINTS:
            ct = "baremetalServers" if re.search(r"adv|scale|hgr|hci|sdl|sds", pc) else "eco"
            groups.setdefault((ep, E.SUBSIDIARIES[ep][0]), []).append((pc, ct))
    if groups:
        return "feeds", groups
    for ep, sub, pc, ct in MAP_DEMO:
        groups.setdefault((ep, sub), []).append((pc, ct))
    return "demo", groups


@app.get("/api/stock/map")
async def api_stock_map(user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Dashboard map: per-datacenter stock level aggregated from the shared poller (never polls OVH directly)."""
    kind, groups = _map_scope(db, user)
    rows, plans, loading = [], set(), False
    for (ep, sub), items in groups.items():
        try:
            r = await _stock_rows(ep, sub, items[:30])
        except RuntimeError:
            continue
        loading = loading or any(f["loading"] for f in r["feeds"])
        for x in r["rows"]:
            x["endpoint"] = ep
        rows += r["rows"]
        plans.update((ep, pc) for pc, _ in items[:30])
    return {"sites": DCM.aggregate(rows, AV_RANK), "levels": DCM.legend(), "loading": loading,
            "scope": {"kind": kind, "plans": len(plans), "label": {"tasks": T("任务型号"), "feeds": T("正在监控的型号"),
                                                                    "demo": T("示例：RISE-1 / ADVANCE-1")}[kind]},
            "now": localtime(time.time()), "nowTs": time.time()}


# ---------------------------------------------------------------- tasks
def _task_or_404(db, user, tid) -> Task:
    t = db.get(Task, tid)
    if not t or (t.user_id != user.id and not user.is_admin):
        raise HTTPException(404)
    return t


def _owned_tasks(db, user):
    return list(db.scalars(select(Task).where(Task.user_id == user.id).order_by(Task.id.desc())))


@app.get("/tasks", response_class=HTMLResponse)
def tasks_center(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    tasks = _owned_tasks(db, user)
    latest = RH.latest_times(db, [task.id for task in tasks])
    views = []
    for task in tasks:
        view = task_view(task)
        view["running"] = task.id in manager.runners
        view["last_restock"] = latest.get(task.id)
        views.append(view)
    views.sort(key=lambda view: not view["running"])
    return render(request, "tasks.html", user, tasks=views,
                  running=sum(view["running"] for view in views),
                  safe=sum(task.pay_mode in ("dry", "notify") for task in tasks))


@app.post("/tasks/batch")
async def tasks_batch(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request, status_code=403)
    selected = {int(value) for value in form.getlist("ids")
                if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}", value)}
    op = form.get("op")
    owned = _owned_tasks(db, user)
    if op == "stop_all":
        running = [task for task in owned if task.id in manager.runners]
        for task in running:
            task.enabled = False
        ids = [task.id for task in running]
        db.commit()
        await asyncio.gather(*(manager.stop(tid) for tid in ids))
        audit(request, user.id, "tasks_stop_all", str(len(ids)))
        flash(request, T("已停止 {0} 个任务", len(ids)))
    elif op == "start_safe":
        candidates = [task for task in owned if task.id in selected and task.id not in manager.runners]
        tg_ok, tg_why = tg_status(db, user.id) if any(task.notify_only for task in candidates) else (True, "")
        started = [task for task in candidates if (task.dry_run or task.notify_only)
                   and (not task.notify_only or tg_ok)]
        ids = [task.id for task in started]
        for task in started:
            task.enabled, task.status, task.status_text = True, "starting", T("启动中")
        db.commit()
        for tid in ids:
            manager.start(tid)
        audit(request, user.id, "tasks_start_safe", str(len(ids)))
        if any(not task.dry_run and not task.notify_only for task in owned if task.id in selected):
            message = T("出于资金安全，真实下单任务需逐条启动，已启动 {0} 个预览/提醒任务", len(ids))
        else:
            message = T("已启动 {0} 个预览或提醒任务", len(ids))
        if not tg_ok:
            message = ljoin(" · ", [message, T("仅提醒任务未启动：{0}", tg_why)])
        flash(request, message, "ok" if tg_ok else "err")
    elif op == "delete_stopped":
        deleted = [task for task in owned if task.id in selected and task.id not in manager.runners]
        ids = [task.id for task in deleted]
        RH.delete_histories(db, ids)
        RP.delete_tasks(db, ids)
        for task in deleted:
            db.delete(task)
        db.commit()
        audit(request, user.id, "tasks_delete_stopped", str(len(deleted)))
        flash(request, T("已删除 {0} 个任务", len(deleted)))
    else:
        raise HTTPException(400, T("不支持此任务操作。"))
    return redirect("/tasks")


@app.get("/tasks/export")
def tasks_export(ids: str = "", user: User = Depends(require_user), db: Session = Depends(get_db)):
    if ids and not re.fullmatch(r"[0-9]{1,12}(?:,[0-9]{1,12})*", ids):
        raise HTTPException(400, T("任务编号格式无效。"))
    selected = {int(value) for value in ids.split(",")} if ids else None
    tasks = [TX.export_task(task, _form_plans(task)) for task in _owned_tasks(db, user)
             if selected is None or task.id in selected]
    return JSONResponse(
        {"schema": TX.SCHEMA, "exported_at": iso(utcnow()).replace("+00:00", "Z"), "tasks": tasks},
        headers={"Content-Disposition": 'attachment; filename="stockhawk-tasks.json"'},
    )


@app.post("/tasks/import")
async def tasks_import(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request, status_code=403)
    text, file = form.get("payload"), form.get("file")
    payload = text.encode("utf-8") if isinstance(text, str) and text.strip() else (
        await file.read(TX.MAX_BYTES + 1) if isinstance(file, UploadFile) else b"")
    if len(payload) > TX.MAX_BYTES:
        raise HTTPException(413, T("导入文件不能超过 256 KB。"))
    try:
        document = TX.Document.model_validate_json(payload)
    except ValidationError:
        raise HTTPException(400, T("任务配置格式无效，请使用 StockHawk 导出的 JSON 文件。")) from None
    if any(task.endpoint not in E.ENDPOINTS or task.catalog_type not in E.CATALOG_TYPES for task in document.tasks):
        raise HTTPException(400, T("任务配置包含不支持的区域或目录。"))
    db.add_all(TX.restore(task, user.id, config.MIN_POLL_INTERVAL) for task in document.tasks)
    db.commit()
    audit(request, user.id, "tasks_import", str(len(document.tasks)))
    flash(request, T("已导入 {0} 个任务，均为已停止。", len(document.tasks)))
    return redirect("/tasks")


@app.get("/tasks/new", response_class=HTMLResponse)
def task_new(request: Request, user: User = Depends(require_user)):
    t = Task(endpoint="ovh-eu", subsidiary="IE", catalog_type="eco", plan_code="", dry_run=True, auto_pay=False,
             poll_interval=max(10.0, config.MIN_POLL_INTERVAL), quantity=1, max_orders=1, os_code="none_64.en",
             duration="P1M", pricing_mode="default", vat_rate=1.23, any_config=False, prebuild=False,
             notify_only=False, alert_cooldown=10)
    qp = request.query_params
    plans = _deep_link_items(qp)
    if plans:
        if qp.get("endpoint") in E.ENDPOINTS:
            t.endpoint = qp["endpoint"]
        if re.fullmatch(r"[A-Za-z]{2,6}", qp.get("subsidiary", "")):
            t.subsidiary = qp["subsidiary"].upper()
    if qp.get("mode") == "notify":
        t.notify_only = True
    with SessionLocal() as db:
        tg_ok, tg_why = tg_status(db, user.id)
        mine = _mine(db, user)
    return render(request, "task_form.html", user, t=t, is_new=True, plans=plans, TG_OK=tg_ok, TG_WHY=tg_why, mine=mine)


@app.get("/tasks/{tid}/edit", response_class=HTMLResponse)
def task_edit(tid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    t = _task_or_404(db, user, tid)
    tg_ok, tg_why = tg_status(db, user.id)
    return render(request, "task_form.html", user, t=t, is_new=False, plans=_form_plans(t), TG_OK=tg_ok, TG_WHY=tg_why,
                  mine=_mine(db, user))


def _plans_with_type(t: Task) -> list[dict]:
    try:
        cfg = json.loads(t.plan_configs or "{}")
    except Exception:
        cfg = {}
    return [{**p, "type": p.get("type") or (cfg.get(p["planCode"]) or {}).get("type") or t.catalog_type} for p in task_plans(t)]


def _form_plans(t: Task) -> list[dict]:
    """Selection items for the task form: legacy rows get the task-wide datacenters copied onto every item."""
    legacy = [d for d in (t.datacenters or "").split(",") if d]
    return [{**p, "dcs": p["dcs"] if p.get("dcs") is not None else list(legacy)} for p in _plans_with_type(t)]


DC_RE = re.compile(r"[a-z]{2,5}")


def _deep_link_items(qp) -> list[dict]:
    """/tasks/new deep links. Single row (Live stock "New task"): plan,type,dc,memory,storage. Several rows:
    repeated item=planCode|type|memory|storage|dc1+dc2 (in priority order)."""
    raw = []
    if qp.get("plan"):
        raw.append((qp.get("plan", ""), qp.get("type", ""), qp.get("memory", ""), qp.get("storage", ""), qp.get("dc", "")))
    for it in qp.getlist("item")[:20]:
        parts = (it.split("|") + [""] * 5)[:5]
        raw.append(tuple(parts))
    out = []
    for pc, ct, mem, sto, dcs in raw:
        if not re.fullmatch(r"[\w.\-]{2,80}", pc or ""):
            continue
        dl = [d for d in re.split(r"[,+ ]", dcs or "") if DC_RE.fullmatch(d)]
        out.append({"planCode": pc, "type": ct if ct in E.CATALOG_TYPES else "eco", "label": "",
                    "memory": (mem or "")[:120], "storage": (sto or "")[:160], "bandwidth": "", "dcs": list(dict.fromkeys(dl))})
    return out


def _f(form, k, cast, default):
    v = form.get(k)
    if v in (None, ""):
        return default
    try:
        return cast(v)
    except Exception:
        return default


@app.post("/tasks/save")
async def task_save(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request)
    tid = _f(form, "id", int, None)
    t = _task_or_404(db, user, tid) if tid else Task(user_id=user.id)
    if tid and tid in manager.runners:
        flash(request, T("请先停止任务再修改"), "err")
        return redirect(f"/tasks/{tid}")
    ep = form.get("endpoint")
    try:
        plist = json.loads(form.get("plans_json") or "[]")
    except Exception:
        plist = []
    legacy_dcs = [d for d in form.getlist("datacenters") if DC_RE.fullmatch(d)]   # pre-v1.9 forms / API clients
    clean, seen = [], set()
    for x in (plist if isinstance(plist, list) else [])[:40]:
        if not isinstance(x, dict):
            continue
        pc = str(x.get("planCode") or "").strip()
        ct = x.get("type") if x.get("type") in E.CATALOG_TYPES else "eco"
        if not re.fullmatch(r"[\w.\-]{2,80}", pc):
            continue
        dcs = x.get("dcs") if isinstance(x.get("dcs"), list) else legacy_dcs
        dcs = list(dict.fromkeys(str(d) for d in dcs if DC_RE.fullmatch(str(d))))[:20]
        item = {"planCode": pc, "type": ct, "label": str(x.get("label") or "")[:120],
                "memory": str(x.get("memory") or "")[:120], "storage": str(x.get("storage") or "")[:160],
                "bandwidth": str(x.get("bandwidth") or "")[:120], "dcs": dcs}
        if x.get("priceCap") not in (None, ""):
            cap = _f(x, "priceCap", float, 0.0)
            if not math.isfinite(cap) or cap <= 0:
                raise HTTPException(400, T("型号首期含税上限必须是大于零的数字"))
            item["priceCap"] = cap
        coupon = str(x.get("coupon") or "").strip()
        if coupon:
            if len(coupon) > 80 or not coupon.isprintable():
                raise HTTPException(400, T("优惠码不能超过 80 个字符或包含换行。"))
            item["coupon"] = coupon
        if x.get("waitForListing") is True:
            item["waitForListing"] = True
        key = (pc, item["memory"], item["storage"], item["bandwidth"], tuple(dcs))
        if key in seen:
            continue
        seen.add(key)
        clean.append(item)
        if len(clean) >= 20:
            break
    if ep not in E.ENDPOINTS or not clean:
        flash(request, T("请选择区域和至少一个型号"), "err")
        return redirect(f"/tasks/{tid}/edit" if tid else "/tasks/new")
    t.endpoint = ep
    TX.set_items(t, clean)
    if tid:
        RP.update(db, tid, [])
    t.subsidiary = re.sub(r"[^A-Z]", "", (form.get("subsidiary") or "IE").upper())[:6] or "IE"
    t.name = (form.get("name") or "").strip()[:100]
    t.extra_addons = ",".join(x for x in form.getlist("extra_addons") if re.fullmatch(r"[\w.\-]{2,120}", x)) if len(clean) == 1 else ""
    t.any_config = bool(form.get("any_config"))
    t.os_code = re.sub(r"[^\w.\-]", "", (form.get("os_code") or "none_64.en"))[:64] or "none_64.en"
    t.duration = form.get("duration") if form.get("duration") in ("P1M", "P3M", "P6M", "P12M", "P24M") else "P1M"
    t.pricing_mode = re.sub(r"[^\w\-]", "", (form.get("pricing_mode") or "default"))[:32] or "default"
    t.quantity = min(10, max(1, _f(form, "quantity", int, 1)))
    t.max_orders = min(50, max(1, _f(form, "max_orders", int, 1)))
    t.price_cap = _f(form, "price_cap", float, None)
    t.vat_rate = min(2.0, max(1.0, _f(form, "vat_rate", float, 1.23)))
    t.poll_interval = max(config.MIN_POLL_INTERVAL, _f(form, "poll_interval", float, 10.0))
    pm = form.get("pay_mode")
    if pm not in PAY_MODE_CN:   # legacy form fields
        pm = "dry" if form.get("dry_run") else ("pay" if form.get("auto_pay") else "order")
    if pm == "notify":
        ok, why = tg_status(db, user.id)
        if not ok:   # server-side guard (the form blocks this too)
            db.rollback()
            flash(request, T("「仅提醒」只通过 Telegram 提醒你：{0}。请先到「通知」页配置 Telegram 再保存", why), "err")
            return redirect(f"/tasks/{tid}/edit" if tid else "/tasks/new?mode=notify")
    t.notify_only = pm == "notify"
    # notify-only is also a dry run, so every order path stays off even if a flag were ignored somewhere
    t.dry_run, t.auto_pay = pm in ("dry", "notify"), pm == "pay"
    t.prebuild = bool(form.get("prebuild")) and pm in ("order", "pay")
    t.alert_cooldown = min(1440, max(0, _f(form, "alert_cooldown", int, 10)))
    if not tid:
        t.status = "stopped"
        db.add(t)
    db.commit()
    audit(request, user.id, "task_update" if tid else "task_create", f"#{t.id} {PAY_MODE_CN[pm]} {t.plan_codes}")
    if form.get("start_now") == "1":
        if error := _task_start_error(db, t):
            flash(request, T("任务已保存，未启动：{0}", error), "err")
        else:
            _activate_task(db, request, user, t)
            flash(request, T("任务已保存并启动"))
        return redirect(f"/tasks/{t.id}")
    flash(request, T("任务已保存（{0}", PAY_MODE_CN[pm]) + (T("，有货只发 Telegram 提醒）") if pm == "notify" else T("，不会下单）") if t.dry_run else T("，有货会真实下单）")))
    return redirect(f"/tasks/{t.id}")


@app.get("/tasks/{tid}", response_class=HTMLResponse)
def task_detail(tid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    t = _task_or_404(db, user, tid)
    orders = list(db.scalars(select(Order).where(Order.task_id == tid).order_by(Order.id.desc()).limit(50)))
    tg_ok, tg_why = tg_status(db, user.id) if t.notify_only else (True, "")
    restocks = RH.read(db, tid)
    retired = RP.read(db, tid)
    return render(request, "task_detail.html", user, t=t, live=manager.state(tid), orders=orders, plans=nice_plans(t),
                  restocks=restocks, restock_stats=RH.task_statistics(db, tid, TZ), restock_limit=RH.LIMIT, retired_plans=retired, lifecycle=RP.lifecycle(t, retired),
                  TG_OK=tg_ok, TG_WHY=tg_why)


def _task_start_error(db, task):
    if task.notify_only:
        ok, why = tg_status(db, task.user_id)
        if not ok:
            return T("「仅提醒」只通过 Telegram 提醒你：{0}。请先到「通知」页配置 Telegram", why)
    if not task.dry_run:
        credential = db.scalar(select(Credential).where(Credential.user_id == task.user_id,
                                                       Credential.endpoint == task.endpoint))
        if not credential or not credential.consumer_key_enc:
            return T("真实下单需要先保存 {0} 的 OVH 密钥（含 Consumer Key）", task.endpoint)
    return ""


def _activate_task(db, request, user, task):
    task.enabled, task.status, task.status_text = True, "starting", T("启动中")
    db.commit()
    audit(request, user.id, "task_start", f"#{task.id}")
    manager.start(task.id)


@app.post("/tasks/{tid}/adopt-successor")
async def adopt_successor(tid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    form = await form_csrf(request, status_code=403)
    task = db.get(Task, tid)
    if task is None or task.user_id != user.id:
        raise HTTPException(404)
    old, new = str(form.get("old_plan") or ""), str(form.get("new_plan") or "")
    if old == new or not all(re.fullmatch(r"[A-Za-z0-9._-]{2,80}", code) for code in (old, new)):
        raise HTTPException(400, T("请选择有效的继任型号。"))
    items = _form_plans(task)
    matching = [item for item in items if item["planCode"] == old]
    if not matching:
        raise HTTPException(409, T("任务型号已改变，请刷新后重试。"))
    catalogs = {}
    for item in matching:
        ctype = item["type"]
        if ctype not in catalogs:
            try:
                catalogs[ctype] = await asyncio.to_thread(get_catalog, task.endpoint, task.subsidiary, ctype)
            except Exception:
                raise HTTPException(502, T("目录暂不可用，请稍后重试。")) from None
        suggestions = find_plan_successors(catalogs[ctype], old, item["label"])
        if not any(choice["planCode"] == new for choice in suggestions):
            raise HTTPException(400, T("继任型号当前不在对应的 OVH 目录中。"))
    runner = manager.runners.get(tid)
    if task.status in ("checkout", "pending_confirm") or (runner and (runner.in_checkout or runner.after_checkout)):
        raise HTTPException(409, T("订单正在结账或核对，请稍后切换型号。"))
    if runner:
        task.enabled = False
        db.commit()
        await manager.stop(tid)
        if tid in manager.runners:
            raise HTTPException(409, T("任务仍在停止，请稍后切换型号。"))
        db.refresh(task)
        if _form_plans(task) != items:
            raise HTTPException(409, T("任务型号已改变，请刷新后重试。"))
    for item in matching:
        item["planCode"] = new
        item["label"] = LB.split_invoice(catalogs[item["type"]]["plans"][new].get("invoiceName") or new)[0]
        for family in ("memory", "storage"):
            item[family] = E.strip_plan_suffix(item[family], old)
    TX.set_items(task, items)
    RP.update(db, tid, [item for item in RP.read(db, tid) if item["planCode"] != old])
    if task.status != "done":
        task.status, task.status_text = "stopped", T("已停止")
    task.enabled = False
    db.commit()
    audit(request, user.id, "task_adopt_successor", f"#{tid} {old} -> {new}")
    flash(request, T("已将 {0} 切换为 {1}", old, new))
    if form.get("restart") == "1":
        if error := _task_start_error(db, task):
            flash(request, T("已切换型号，未启动：{0}", error), "err")
        else:
            _activate_task(db, request, user, task)
    return redirect(f"/tasks/{tid}")


@app.post("/tasks/{tid}/start")
async def task_start(tid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    await form_csrf(request)
    task = _task_or_404(db, user, tid)
    if error := _task_start_error(db, task):
        flash(request, error, "err")
    else:
        _activate_task(db, request, user, task)
        flash(request, T("任务已启动"))
    return redirect(f"/tasks/{tid}")


@app.post("/tasks/{tid}/stop")
async def task_stop(tid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    await form_csrf(request)
    t = _task_or_404(db, user, tid)
    t.enabled = False
    db.commit()
    await manager.stop(tid)
    audit(request, user.id, "task_stop", f"#{tid}")
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True})
    flash(request, T("任务已停止"))
    back = (await request.form()).get("next") or ""
    return redirect(back if back in ("/",) else f"/tasks/{tid}")   # local paths only (no open redirect)


@app.post("/tasks/{tid}/clone")
async def task_clone(tid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    await form_csrf(request)
    t = _task_or_404(db, user, tid)
    skip = {"id", "user_id", "status", "status_text", "orders_done", "polls", "last_poll_at", "enabled", "created_at", "updated_at"}
    n = Task(**{c.name: getattr(t, c.name) for c in Task.__table__.columns if c.name not in skip})
    n.user_id, n.name, n.status = user.id, ((t.name or t.plan_label or t.plan_code)[:90] + T("（副本）")), "stopped"
    db.add(n)
    db.commit()
    audit(request, user.id, "task_clone", f"#{tid} -> #{n.id}")
    flash(request, T("已复制为任务 #{0}（未启动），可修改后再启动", n.id))
    return redirect(f"/tasks/{n.id}/edit")


@app.post("/tasks/{tid}/delete")
async def task_delete(tid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    await form_csrf(request)
    t = _task_or_404(db, user, tid)
    await manager.stop(tid)
    RH.delete_histories(db, [tid])
    RP.delete_tasks(db, [tid])
    db.delete(t)
    db.commit()
    audit(request, user.id, "task_delete", f"#{tid}")
    flash(request, T("任务已删除"))
    return redirect("/")


def _logs_payload(db, t: Task, after: int) -> dict:
    q = select(TaskLog).where(TaskLog.task_id == t.id)
    if after:
        rows = list(db.scalars(q.where(TaskLog.id > after).order_by(TaskLog.id).limit(500)))
    else:
        rows = list(reversed(list(db.scalars(q.order_by(TaskLog.id.desc()).limit(300)))))
    st = manager.state(t.id) or {}
    lifecycle = RP.lifecycle(t, RP.read(db, t.id)) if t.status == "error" else t.status
    return {"status": t.status, "status_cn": STATUS_CN.get(t.status, t.status), "status_text": t.status_text,
            "lifecycle": lifecycle,
            "running": t.id in manager.runners, "polls": st.get("polls", 0), "in_stock": st.get("in_stock"),
            "lastPoll": st.get("last_poll"), "lastMs": st.get("last_ms", 0), "phase": st.get("phase"),
            "feedError": st.get("feed_error"), "ordersDone": t.orders_done, "now": time.time(),
            "stock": st.get("stock", []), "prebuilt": st.get("prebuilt"), "slots": st.get("slots", []),
            "logs": [{"id": r.id, "ts": localtime(r.ts), "iso": iso(r.ts), "marker": r.marker, "msg": r.msg} for r in rows]}


@app.get("/api/tasks/{tid}/logs")
def api_logs(tid: int, after: int = 0, user: User = Depends(require_user), db: Session = Depends(get_db)):
    return _logs_payload(db, _task_or_404(db, user, tid), after)


SSE_LIFETIME = 25.0   # each stream ends after this; EventSource reconnects in ~1s (keeps restarts/shutdown fast)


@app.get("/api/tasks/{tid}/stream")
async def api_log_stream(tid: int, request: Request, after: int = 0, user: User = Depends(require_user),
                         db: Session = Depends(get_db)):
    """Server-Sent Events: new log lines + live task state, pushed within ~1s. Same data as /logs."""
    _task_or_404(db, user, tid)
    db.close()   # don't hold a SQLite read transaction open for the life of the stream
    try:
        after = max(after, int(request.headers.get("last-event-id") or 0))
    except ValueError:
        pass
    uid, admin = user.id, user.is_admin

    def snapshot(a: int) -> dict | None:
        with SessionLocal() as s:
            t = s.get(Task, tid)
            if not t or (t.user_id != uid and not admin):
                return None
            return _logs_payload(s, t, a)

    async def gen():
        nonlocal after
        yield "retry: 1000\n\n"
        end, last_sig, last_sent = time.monotonic() + SSE_LIFETIME, None, 0.0
        while time.monotonic() < end:
            if await request.is_disconnected():
                return
            d = await asyncio.to_thread(snapshot, after)
            if d is None:
                yield "event: gone\ndata: {}\n\n"
                return
            sig = (d["status"], d["status_text"], d["running"], d["polls"], d["in_stock"], d["prebuilt"], d["phase"])
            if d["logs"] or sig != last_sig or time.monotonic() - last_sent > 10:
                if d["logs"]:
                    after = d["logs"][-1]["id"]
                last_sig, last_sent = sig, time.monotonic()
                yield f"id: {after}\ndata: {json.dumps(d, ensure_ascii=False, default=str)}\n\n"
            await asyncio.sleep(1.0)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


@app.get("/api/tasks/running")
def api_running(user: User = Depends(require_user), db: Session = Depends(get_db)):
    """Live strip on the task pages: every running task of this user."""
    out = []
    for t in db.scalars(select(Task).where(Task.user_id == user.id).order_by(Task.id)):
        st = manager.state(t.id)
        if st is None:
            continue
        pm = t.pay_mode
        out.append({"id": t.id, "name": t.name or "", "plans": [{"code": p["planCode"], "name": p["name"], "cpu": p["cpu"]} for p in nice_plans(t)],
                    "mode": pm, "modeCn": PAY_MODE_CN[pm], "polls": st.get("polls", 0), "lastPoll": st.get("last_poll"),
                    "lastMs": st.get("last_ms", 0), "inStock": bool(st.get("in_stock")), "phase": st.get("phase"),
                    "statusText": t.status_text, "ordersDone": t.orders_done, "maxOrders": t.max_orders,
                    "interval": t.poll_interval, "error": st.get("feed_error")})
    return {"now": time.time(), "tasks": out}


@app.get("/orders", response_class=HTMLResponse)
def orders_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    orders = list(db.scalars(select(Order).where(Order.user_id == user.id).order_by(Order.id.desc()).limit(300)))
    eps, guide = account_ctx(db, user)
    app_orders = {}
    for o in orders:
        if o.order_id and o.kind == "order":
            app_orders.setdefault(str(o.order_id), o.task_id)
    return render(request, "orders.html", user, orders=orders, account_eps=eps, app_orders=app_orders, guide=guide)


@app.get("/orders/{oid}", response_class=HTMLResponse)
def order_detail(oid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    o = db.get(Order, oid)
    if not o or o.user_id != user.id:
        raise HTTPException(404)
    try:
        spec = json.loads(o.spec_json) if o.spec_json else None
    except Exception:
        spec = None
    try:
        detail = json.loads(o.detail or "{}")
    except Exception:
        detail = {}
    official = spec.get("official") if spec else None
    if not official and o.plan_code:
        from .tracker import official_for
        try:
            official = official_for(o)[0]
        except Exception:
            official = None
    task = db.get(Task, o.task_id) if o.task_id else None
    reference = official if official and not official.get("note") else None
    hardware_result, hardware_states = HW.compare(reference, spec.get("actual") if spec else None)
    return render(request, "order_detail.html", user, o=o, spec=spec, official=official, detail=detail, task=task,
                  OVH_STATUS_CN=A.ORDER_STATUS_CN, attempt_stages=E.ATTEMPT_STAGES,
                  hardware_result=hardware_result, hardware_states=hardware_states, hardware_labels=HW.ROW_STATES,
                  order_endpoint=o.endpoint or (task.endpoint if task else ""))


@app.post("/orders/{oid}/check")
async def order_check(oid: int, request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    await form_csrf(request)
    o = db.get(Order, oid)
    if not o or o.user_id != user.id or o.kind != "order":
        raise HTTPException(404)
    if not limiter.check(f"oc:{user.id}", 6, 60):
        flash(request, T("检查过于频繁，请稍后再试"), "err")
        return redirect(f"/orders/{oid}")
    if o.track_state in ("", "timeout"):
        o.track_state = "tracking"
        db.commit()
    audit(request, user.id, "order_check", f"#{o.order_id}")
    res = await asyncio.to_thread(check_order, oid)
    flash(request, T("已向 OVH 查询：") + (T("状态 {0}", A.ORDER_STATUS_CN.get(res.get('status'), res.get('status'))) if res.get("status")
                                        else T("暂时无法查询（") + (res.get("error") or (T("缺少密钥") if res.get("nocreds") else T("未知"))) + T("）"))
          + (T("，已交付") if res.get("delivered") else ""))
    return redirect(f"/orders/{oid}")


@app.get("/api/account")
async def api_account(request: Request, refresh: int = 0, user: User = Depends(require_user),
                      db: Session = Depends(get_db)):
    """Existing OVH orders and dedicated servers, read-only. Returns cached data at once and fetches in the
    background (5 min cache); the page polls while `loading` is true."""
    from .worker import load_creds
    out = []
    for ep in E.ENDPOINTS:
        creds = load_creds(user.id, ep)
        if not creds or not all(creds):
            continue
        entry = A.cache.get(user.id, ep, creds, refresh=bool(refresh) and limiter.check(f"ar:{user.id}:{ep}", 10, 600))
        billing = entry.pop("billing", {})
        data = entry["data"] or {}
        servers = data.get("servers")
        if servers and servers["rows"]:
            summaries = HW.comparison_summaries(db, user.id, ep, servers["rows"], billing)
            aliases = SA.read(db, user.id, ep, [row["name"] for row in servers["rows"]])
            if summaries or aliases:
                rows = [{**row, "comparison": summaries.get(row["name"]), "alias": aliases.get(row["name"], "")}
                        for row in servers["rows"]]
                entry = {**entry, "data": {**data, "servers": {**servers, "rows": rows}}}
        out.append(entry)
    db.commit()
    return {"endpoints": out, "ttl": A.CACHE_TTL, "orderDays": A.ORDER_DAYS, "orderLimit": A.ORDER_LIMIT}


# ---------------------------------------------------------------- OVH account management
def _ovh_account_client(user: User, endpoint: str):
    from .worker import load_creds
    if endpoint not in E.ENDPOINTS:
        raise HTTPException(404)
    creds = load_creds(user.id, endpoint)
    if not creds:
        raise HTTPException(404)
    return E.make_client(endpoint, *creds, timeout=(4, 12))


@app.get("/ovh", response_class=HTMLResponse)
async def ovh_account(request: Request, endpoint: str = "", section: str = "overview", message_id: int | None = None,
                      user: User = Depends(require_user), db: Session = Depends(get_db)):
    sections = {
        "overview": (T("账户概览"), OV.account_overview), "vps": (T("VPS 清单"), OV.vps_inventory),
        "billing": (T("账单与退款"), OV.billing), "messages": (T("OVH 邮件"), OV.messages),
    }
    if section not in sections:
        raise HTTPException(404)
    eps, _ = account_ctx(db, user)
    endpoint = endpoint or next(iter(eps), "")
    view = {}
    if endpoint:
        c = _ovh_account_client(user, endpoint)
        if not limiter.check(f"ovh_view:{user.id}", 20, 60):
            raise HTTPException(429, T("请求过于频繁"))
        if section == "messages" and message_id is not None:
            view = {"message": await asyncio.to_thread(OV.message, c, message_id)}
        else:
            view = await asyncio.to_thread(sections[section][1], c)
            if section == "vps":
                cred = next((row for row in FL.verified_credentials(db, user.id) if row.endpoint == endpoint), None)
                if cred:
                    FL.inventory.remember_vps(cred, view["vps"]["rows"])
    return render(request, "ovh_account.html", user, endpoints=eps, endpoint=endpoint, section=section,
                  sections={key: title for key, (title, _) in sections.items()}, **view)


@app.get("/ovh/{endpoint}/orders/{order_id}", response_class=HTMLResponse)
async def ovh_order(endpoint: str, order_id: int, request: Request, user: User = Depends(require_user)):
    c = _ovh_account_client(user, endpoint)
    if order_id <= 0:
        raise HTTPException(404)
    if not limiter.check(f"ovh_view:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    view = await asyncio.to_thread(OV.order_timeline, c, order_id)
    if view.get("error") == "unavailable":
        raise HTTPException(404)
    local_order = None
    try:
        with SessionLocal() as sdb:
            local_order = sdb.scalar(select(Order).where(Order.user_id == user.id, Order.endpoint == endpoint,
                                                        Order.order_id == str(order_id), Order.kind == "order").order_by(Order.id.desc()))
    except Exception:
        local_order = None
    return render(request, "ovh_order.html", user, endpoint=endpoint, order_id=order_id, local_order=local_order, **view)


@app.get("/ovh/{endpoint}/orders/{order_id}/payment", response_class=HTMLResponse)
async def ovh_payment_page(endpoint: str, order_id: int, request: Request, user: User = Depends(require_user)):
    c = _ovh_account_client(user, endpoint)
    if order_id <= 0:
        raise HTTPException(404)
    if not limiter.check(f"ovh_view:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    view = {}
    try:
        view["payment"] = await asyncio.to_thread(OP.payment_quote, c, user.id, endpoint, order_id)
    except OP.PaymentUnavailable as exc:
        view["problem"] = str(exc)
    except ResourceNotFoundError:
        raise HTTPException(404) from None
    except A.Denied:
        view["problem"] = T("OVH 密钥缺少读取订单付款信息的权限。")
    except Exception:
        view["problem"] = T("暂时无法核对 OVH 订单付款信息。")
    return render(request, "ovh_payment.html", user, endpoint=endpoint, order_id=order_id, **view)


@app.post("/ovh/{endpoint}/orders/{order_id}/payment")
async def ovh_payment_submit(endpoint: str, order_id: int, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _ovh_account_client(user, endpoint)
    if order_id <= 0:
        raise HTTPException(404)
    if form.get("confirm") != "yes" or not form.get("choice"):
        raise HTTPException(400, T("请选择付款方式并确认账户和金额。"))
    if not limiter.check(f"order_payment:{user.id}", 5, 60):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    try:
        await asyncio.to_thread(OP.submit_payment, c, user.id, endpoint, order_id,
                                str(form.get("confirmation") or ""), str(form["choice"]))
        audit(request, user.id, "order_payment", f"{endpoint} #{order_id}")
        flash(request, T("付款请求已提交。请刷新核对 OVH 状态，如需银行验证请在 OVH 完成。"))
        return redirect(f"/ovh/{endpoint}/orders/{order_id}")
    except OP.PaymentUnavailable as exc:
        flash(request, str(exc), "err")
    except Exception:
        flash(request, T("付款流程未完成，请先核对 OVH 订单状态。"), "err")
    return redirect(f"/ovh/{endpoint}/orders/{order_id}/payment")


@app.get("/ovh/{endpoint}/support", response_class=HTMLResponse)
async def support_index(endpoint: str, request: Request, page: int = 1, status: str = "", q: str = "", server: str = "",
                        user: User = Depends(require_user)):
    c = _server_client(user, endpoint, server) if server else _ovh_account_client(user, endpoint)
    if not 1 <= page <= 100 or status not in ("", "open", "closed") or len(q) > 160:
        raise HTTPException(400)
    if not limiter.check(f"ovh_view:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    if server:
        await _read_service_view(A._owned_server_path, c, server)
    view = await asyncio.to_thread(SP.list_tickets, c, page, status, q.strip())
    return render(request, "support_tickets.html", user, endpoint=endpoint, page=page, status=status, q=q,
                  categories=SP.CATEGORIES, products=SP.PRODUCTS, server=server,
                  official_chat=endpoint in SP.CHAT_REGIONS, **view)


@app.post("/ovh/{endpoint}/support/chat")
async def support_chat(endpoint: str, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _ovh_account_client(user, endpoint)
    if not limiter.check(f"ovh_chat:{user.id}:{endpoint}", 3, 60):
        raise HTTPException(429, T("请求过于频繁"))
    try:
        url = await asyncio.to_thread(SP.official_chat, c, endpoint, str(form.get("product") or ""))
    except SP.InvalidTicket as e:
        raise HTTPException(400, str(e)) from None
    except A.Denied:
        raise HTTPException(403, T("在线客服需要 OVH 密钥具备 GET /me 和 POST /auth/token 权限。")) from None
    except Exception:
        raise HTTPException(502, T("暂时无法取得 OVH 官方聊天会话。")) from None
    return RedirectResponse(url, status_code=303, headers={"Cache-Control": "no-store, private", "Referrer-Policy": "no-referrer"})


@app.get("/ovh/{endpoint}/support/{ticket_id}", response_class=HTMLResponse)
async def support_detail(endpoint: str, ticket_id: int, request: Request, user: User = Depends(require_user)):
    c = _ovh_account_client(user, endpoint)
    if ticket_id <= 0:
        raise HTTPException(404)
    if not limiter.check(f"ovh_view:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    view = await asyncio.to_thread(SP.ticket_detail, c, ticket_id)
    if view.get("error") == "unavailable":
        raise HTTPException(404)
    return render(request, "support_ticket.html", user, endpoint=endpoint, ticket_id=ticket_id, **view)


@app.post("/ovh/{endpoint}/support")
async def support_create(endpoint: str, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _ovh_account_client(user, endpoint)
    target = f"/ovh/{endpoint}/support"
    if not limiter.check(f"support_write:{user.id}", 2, 60):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    try:
        ticket = await asyncio.to_thread(SP.create_ticket, c, *(str(form.get(k) or "").strip()
                                        for k in ("subject", "body", "category", "product", "service_name")))
        audit(request, user.id, "support_create", f"{endpoint} #{ticket or ''}")
        flash(request, T("已提交 OVH 工单。"))
        return redirect(f"{target}/{ticket}" if ticket else target)
    except SP.InvalidTicket as exc:
        flash(request, str(exc), "err")
    except A.Denied:
        flash(request, T("当前 OVH 密钥缺少工单写入权限。"), "err")
    except Exception:
        flash(request, T("OVH 未确认工单操作结果，请先刷新核对。"), "err")
    return redirect(target)


@app.post("/ovh/{endpoint}/support/{ticket_id}")
async def support_action(endpoint: str, ticket_id: int, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _ovh_account_client(user, endpoint)
    if ticket_id <= 0:
        raise HTTPException(404)
    if not limiter.check(f"support_write:{user.id}", 2, 60):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    action = str(form.get("action") or "")
    try:
        await asyncio.to_thread(SP.change_ticket, c, ticket_id, action, str(form.get("body") or "").strip())
        audit(request, user.id, "support_" + action, f"{endpoint} #{ticket_id}")
        flash(request, T("已提交 OVH 工单操作。"))
    except SP.InvalidTicket as exc:
        flash(request, str(exc), "err")
    except A.Denied:
        flash(request, T("当前 OVH 密钥缺少工单写入权限。"), "err")
    except Exception:
        flash(request, T("OVH 未确认工单操作结果，请先刷新核对。"), "err")
    return redirect(f"/ovh/{endpoint}/support/{ticket_id}")


# ---------------------------------------------------------------- dedicated servers
async def _server_directory_rows(user, db):
    if not limiter.check(f"server_directory:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    endpoints, _ = account_ctx(db, user)

    async def entries(endpoint):
        rows = A.cache.server_directory(user.id, endpoint)
        if rows is None:
            try:
                client = _ovh_account_client(user, endpoint)
                rows = await asyncio.to_thread(A.fetch_server_directory, client)
            except Exception:
                return [], endpoint
        aliases = SA.read(db, user.id, endpoint, [row["name"] for row in rows])
        return [{**row, "endpoint": endpoint, "alias": aliases.get(row["name"], "")} for row in rows], None

    data = await asyncio.gather(*(entries(endpoint) for endpoint in endpoints))
    db.commit()
    return {"rows": [row for rows, _ in data for row in rows], "failed": [endpoint for _, endpoint in data if endpoint]}


@app.get("/fleet", response_class=HTMLResponse)
async def fleet_page(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    fleet = FL.view(db, user.id)
    db.commit()
    return render(request, "fleet.html", user, fleet=fleet)


@app.get("/api/fleet")
async def api_fleet(user: User = Depends(require_user), db: Session = Depends(get_db)):
    fleet = FL.view(db, user.id)
    db.commit()
    return fleet


@app.get("/api/cmdk")
def command_palette(user: User = Depends(require_user), db: Session = Depends(get_db)):
    destinations = {"/": T("控制台"), "/fleet": T("服务器资产"), "/stock": T("实时库存"),
                    "/tasks": T("抢购任务"), "/tasks/new": T("新建抢购任务"), "/orders": T("订单记录"),
                    "/ovh": T("OVH 账户"), "/keys": T("OVH 密钥"), "/notify": T("消息通知"), "/account": T("账号与安全")}
    if user.is_admin:
        destinations["/admin"] = T("系统状态")
    items = [{"kind": "page", "title": title, "subtitle": "", "url": url} for url, title in destinations.items()]
    for task in _owned_tasks(db, user):
        items.append({"kind": "task", "title": task.name or task.plan_label or task.plan_code,
                      "subtitle": f"#{task.id} · {task.plan_label} {task.plan_codes or task.plan_code}", "url": f"/tasks/{task.id}"})
    orders = db.scalars(select(Order).where(Order.user_id == user.id).order_by(Order.id.desc()).limit(50))
    for order in orders:
        items.append({"kind": "order", "title": f"#{order.order_id or order.id} · {order.plan_code}",
                      "subtitle": order.server_name, "url": f"/orders/{order.id}"})
    for asset in FL.cached_assets(db, user.id):
        items.append({"kind": asset["kind"], "title": asset["alias"] or asset["display"] or asset["name"],
                      "subtitle": " · ".join(filter(None, [asset["name"], *asset["ips"], asset["dc"], asset["endpoint"]])),
                      "url": asset["url"]})
    db.commit()
    return {"items": items}


@app.get("/api/server-directory")
async def api_server_directory(user: User = Depends(require_user), db: Session = Depends(get_db)):
    return await _server_directory_rows(user, db)


@app.get("/servers")
async def servers_open(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)):
    directory = await _server_directory_rows(user, db)
    if directory["rows"]:
        selected = directory["rows"][0]
        return redirect(str(request.url_for("server_comparison", endpoint=selected["endpoint"], name=selected["name"])))
    flash(request, T("暂时无法读取服务器清单。") if directory["failed"] else T("暂无可查询的独服。"), "err")
    return redirect("/#myservers")


def _server_client(user: User, endpoint: str, name: str):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", name):
        raise HTTPException(404)
    return _ovh_account_client(user, endpoint)


async def _read_service_view(fn, client, *args):
    try:
        return await asyncio.to_thread(fn, client, *args)
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except A.Denied:
        raise HTTPException(403, T("OVH 密钥缺少服务器读取权限")) from None
    except A.InvalidInstallTemplate:
        raise HTTPException(400, T("请选择这台服务器支持的 Debian 版本")) from None
    except Exception:
        raise HTTPException(502, T("暂时无法读取服务器详情")) from None


@app.get("/servers/{endpoint}/{name}/inspection", response_class=HTMLResponse)
async def server_inspection(endpoint: str, name: str, request: Request, section: str = "maintenance",
                            user: User = Depends(require_user)):
    c = _server_client(user, endpoint, name)
    if section not in SD.SERVER_SECTIONS:
        raise HTTPException(404)
    if not limiter.check(f"ovh_view:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    if section == "ip":
        view = await _read_service_view(SIP.ip_settings, c, name)
    elif section == "network":
        view = await _read_service_view(SV.network_settings, c, name)
    elif section == "options":
        view = await _read_service_view(SB.backup_settings, c, name, endpoint)
    else:
        view = {"panels": await _read_service_view(SD.server_inspection, c, name, section)}
    return render(request, "server_inspection.html", user, endpoint=endpoint, service_name=name, section=section,
                  sections=SD.SERVER_SECTIONS, **view)


@app.post("/servers/{endpoint}/{name}/inspection/ip")
async def server_ip_action(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _server_client(user, endpoint, name)
    action = form.get("action")
    if action not in SIP.ACTIONS:
        raise HTTPException(400)
    if not limiter.check(f"server_ip:{user.id}:{endpoint}:{name}", 1, 5):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    try:
        await asyncio.to_thread(SIP.change_ip_settings, c, name, action,
                                str(form.get("address") or ""), str(form.get("hostname") or ""))
        audit(request, user.id, "server_" + action, f"{endpoint}/{name}")
        flash(request, T("已提交 IP 与 DNS 设置。"))
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except SD.InvalidServiceAction as exc:
        flash(request, str(exc), "err")
    except A.Denied:
        flash(request, T("OVH 密钥缺少此操作的权限"), "err")
    except Exception:
        flash(request, T("OVH 未确认设置结果，请刷新后核对。"), "err")
    return redirect(f"/servers/{endpoint}/{name}/inspection?section=ip")


@app.post("/servers/{endpoint}/{name}/inspection/network")
async def server_network_action(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _server_client(user, endpoint, name)
    action = form.get("action")
    if action not in SV.ACTIONS:
        raise HTTPException(400)
    if not limiter.check(f"server_network_change:{user.id}:{endpoint}:{name}", 1, 5):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    options = {field: str(form.get(field) or "").strip() for field in ("address", "mac", "rack", "machine", "kind")}
    try:
        task = await asyncio.to_thread(SV.change_network, c, name, action, **options)
        task_id = (task or {}).get("taskId") or (task or {}).get("id")
        audit(request, user.id, "server_" + action, f"{endpoint}/{name} task={task_id}")
        flash(request, T("已提交网络变更（OVH 任务 #{0}）", task_id) if task_id else T("已提交网络变更。"))
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except SD.InvalidServiceAction as e:
        flash(request, str(e), "err")
    except A.Denied:
        flash(request, T("OVH 密钥缺少此操作的权限"), "err")
    except Exception:
        flash(request, T("OVH 未确认设置结果，请刷新后核对。"), "err")
    return redirect(f"/servers/{endpoint}/{name}/inspection?section=network")


@app.post("/servers/{endpoint}/{name}/inspection/backup")
async def server_backup_action(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _server_client(user, endpoint, name)
    action = form.get("action")
    if action not in SB.ACTIONS:
        raise HTTPException(400)
    if action == "delete-storage" and form.get("confirm_name") != name:
        raise HTTPException(400, T("请输入页面显示的服务器名确认操作。"))
    if not limiter.check(f"server_backup:{user.id}:{endpoint}:{name}", 1, 5):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    try:
        task = await asyncio.to_thread(SB.change_backup, c, name, endpoint, action, str(form.get("block") or ""),
                                       tuple(form.getlist("protocol")))
        task_id = (task or {}).get("taskId")
        audit(request, user.id, "backup_" + action, f"{endpoint}/{name} task={task_id}")
        flash(request, T("已提交备份设置（OVH 任务 #{0}）", task_id) if task_id else T("已提交备份设置。"))
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except SD.InvalidServiceAction as exc:
        flash(request, str(exc), "err")
    except A.Denied:
        flash(request, T("OVH 密钥缺少此操作的权限"), "err")
    except Exception:
        flash(request, T("OVH 未确认设置结果，请刷新后核对。"), "err")
    return redirect(f"/servers/{endpoint}/{name}/inspection?section=options")


@app.get("/vps/{endpoint}/{name}", response_class=HTMLResponse)
async def vps_detail(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    c = _server_client(user, endpoint, name)
    if not limiter.check(f"ovh_view:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    view = await _read_service_view(SD.vps_detail, c, name)
    return render(request, "vps_detail.html", user, endpoint=endpoint, vps_actions=SD.VPS_ACTIONS, **view)


@app.post("/vps/{endpoint}/{name}")
async def vps_action(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _server_client(user, endpoint, name)
    action = str(form.get("action") or "")
    desc = str(form.get("description") or "").strip()
    if action not in SD.VPS_ACTIONS or len(desc) > 160:
        raise HTTPException(400)
    if not limiter.check(f"server_action:{user.id}:{endpoint}:{name}", 3, 60):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    try:
        task_id = await asyncio.to_thread(SD.request_vps_action, c, name, action, desc)
        audit(request, user.id, "vps_" + action, f"{endpoint}/{name} task={task_id}")
        flash(request, T("已提交 VPS 操作。"))
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except A.Denied:
        flash(request, T("OVH 密钥缺少此操作的权限"), "err")
    except Exception:
        flash(request, T("OVH 未确认操作结果，请核对当前状态和最近任务"), "err")
    return redirect(f"/vps/{endpoint}/{name}")


@app.get("/vps/{endpoint}/{name}/maintenance", response_class=HTMLResponse)
async def vps_maintenance(endpoint: str, name: str, request: Request, tab: str = "system",
                          user: User = Depends(require_user)):
    c = _server_client(user, endpoint, name)
    if tab not in SD.VPS_MAINTENANCE:
        raise HTTPException(404)
    if not limiter.check(f"ovh_view:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    view = await _read_service_view(SD.vps_maintenance, c, name, tab)
    return render(request, "vps_maintenance.html", user, endpoint=endpoint, service_name=name,
                  tab=tab, tabs=SD.VPS_MAINTENANCE, vault_keys=_available_ssh_keys(user.id, endpoint), **view)


@app.post("/vps/{endpoint}/{name}/maintenance")
async def vps_maintenance_action(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _server_client(user, endpoint, name)
    action = form.get("action")
    if action not in ("rebuild", "restore", "delete", "reverse"):
        raise HTTPException(400)
    if action != "reverse" and form.get("confirm_name") != name:
        raise HTTPException(400, T("请输入页面显示的 VPS 服务名确认操作。"))
    if not limiter.check(f"vps_maintenance:{user.id}:{endpoint}:{name}", 1, 8):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    tab = "dns" if action == "reverse" else "system"
    try:
        if action == "rebuild":
            await asyncio.to_thread(SD.request_vps_rebuild, c, name, str(form.get("image_id") or ""),
                                    str(form.get("ssh_key") or ""), str(form.get("public_key") or "").strip())
        elif action in ("restore", "delete"):
            await asyncio.to_thread(SD.request_vps_snapshot_change, c, name, action, str(form.get("snapshot_id") or ""))
        else:
            await asyncio.to_thread(SD.change_vps_reverse, c, name, str(form.get("address") or ""), str(form.get("reverse") or ""))
        audit(request, user.id, "vps_" + action, f"{endpoint}/{name}")
        flash(request, T("已提交 VPS 操作。"))
    except SD.InvalidServiceAction as exc:
        flash(request, str(exc), "err")
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except A.Denied:
        flash(request, T("OVH 密钥缺少此操作的权限"), "err")
    except Exception:
        flash(request, T("OVH 未确认操作结果，请核对当前状态和最近任务"), "err")
    return redirect(f"/vps/{endpoint}/{name}/maintenance?tab={tab}")


@app.post("/servers/{endpoint}/{name}/console", name="server_console")
@app.post("/vps/{endpoint}/{name}/console", name="vps_console")
async def service_console(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    await form_csrf(request)
    c = _server_client(user, endpoint, name)
    kind = "vps" if request.scope["route"].name == "vps_console" else "servers"
    if not limiter.check(f"console:{user.id}:{endpoint}:{name}", 1, 20):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    try:
        url = await asyncio.to_thread(SD.open_console, c, name, kind, client_ip(request))
        audit(request, user.id, "service_console", f"{endpoint}/{name}")
        return RedirectResponse(url, status_code=303, headers={"Referrer-Policy": "no-referrer"})
    except SD.InvalidServiceAction as exc:
        flash(request, str(exc), "err")
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except A.Denied:
        flash(request, T("OVH 密钥缺少此操作的权限"), "err")
    except Exception:
        flash(request, T("暂时无法打开网页控制台，请到 OVH 官方面板核对。"), "err")
    return redirect(f"/{kind}/{endpoint}/{name}")


@app.get("/servers/{endpoint}/{name}/renewal", name="server_renewal", response_class=HTMLResponse)
@app.get("/vps/{endpoint}/{name}/renewal", name="vps_renewal", response_class=HTMLResponse)
async def service_renewal(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    c = _server_client(user, endpoint, name)
    kind = "vps" if request.scope["route"].name == "vps_renewal" else "servers"
    if not limiter.check(f"ovh_view:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    renewal = await _read_service_view(SD.renewal_settings, c, name, kind, kind == "servers")
    return render(request, "service_renewal.html", user, endpoint=endpoint, service_name=name, kind=kind,
                  renewal=renewal, mode_names=SD.RENEW_MODES)


@app.post("/servers/{endpoint}/{name}/renewal", name="server_renewal_action")
@app.post("/vps/{endpoint}/{name}/renewal", name="vps_renewal_action")
async def service_renewal_action(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _server_client(user, endpoint, name)
    kind = "vps" if request.scope["route"].name == "vps_renewal_action" else "servers"
    mode = str(form.get("mode") or "")
    if mode not in SD.RENEW_MODES or form.get("confirm") != "yes":
        raise HTTPException(400, T("请选择并确认续费方式。"))
    if not limiter.check(f"renewal:{user.id}:{endpoint}:{name}", 1, 8):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    try:
        await asyncio.to_thread(SD.change_renewal, c, name, kind, str(form.get("current_mode") or ""),
                                str(form.get("current_period") or ""), mode)
        audit(request, user.id, "service_renewal", f"{endpoint}/{name} {mode}")
        flash(request, T("已保存续费方式。"))
    except SD.InvalidServiceAction as exc:
        flash(request, str(exc), "err")
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except A.Denied:
        flash(request, T("OVH 密钥缺少此操作的权限"), "err")
    except Exception:
        flash(request, T("OVH 未确认续费设置，请刷新并核对。"), "err")
    return redirect(f"/{kind}/{endpoint}/{name}/renewal")


@app.get("/servers/{endpoint}/{name}/network", response_class=HTMLResponse)
async def server_network(endpoint: str, name: str, request: Request, period: str = "daily",
                         user: User = Depends(require_user)):
    c = _server_client(user, endpoint, name)
    if period not in OV.PERIODS:
        raise HTTPException(400, T("请选择有效的流量周期"))
    if not limiter.check(f"ovh_view:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    try:
        view = await asyncio.to_thread(OV.server_network, c, name, period)
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except A.Denied:
        raise HTTPException(403, T("OVH 密钥缺少服务器读取权限")) from None
    except Exception:
        raise HTTPException(502, T("暂时无法读取服务器详情")) from None
    return render(request, "server_network.html", user, endpoint=endpoint, server_name=name, period=period,
                  periods=OV.PERIODS, **view)


@app.get("/servers/{endpoint}/{name}/installation", response_class=HTMLResponse)
async def server_installation(endpoint: str, name: str, request: Request, system: str = "",
                              user: User = Depends(require_user)):
    c = _server_client(user, endpoint, name)
    if not limiter.check(f"ovh_view:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    view = await _read_service_view(IS.view, c, name, system)
    return render(request, "server_installation.html", user, endpoint=endpoint, service_name=name,
                  vault_keys=_available_ssh_keys(user.id, endpoint), **view)


@app.get("/servers/{endpoint}/{name}", response_class=HTMLResponse)
async def server_detail(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    c = _server_client(user, endpoint, name)
    if not limiter.check(f"server_detail:{user.id}", 30, 60):
        raise HTTPException(429, T("请求过于频繁"))
    try:
        view = await asyncio.to_thread(A.fetch_server_detail, c, name)
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except A.Denied:
        raise HTTPException(403, T("OVH 密钥缺少服务器读取权限")) from None
    except Exception:
        raise HTTPException(502, T("暂时无法读取服务器详情")) from None
    local_order = None
    comparison = {}
    try:
        with SessionLocal() as sdb:
            local_order = sdb.scalar(select(Order).where(Order.user_id == user.id, Order.endpoint == endpoint,
                                                        Order.server_name == name, Order.kind == "order").order_by(Order.id.desc()))
            comparison = HW.comparison_summaries(sdb, user.id, endpoint, [view["server"]]).get(name, {})
            view["server"]["alias"] = SA.read(sdb, user.id, endpoint, [name]).get(name, "")
            sdb.commit()
    except Exception:
        local_order = None
    if not comparison and HW.has_hardware(view["server"].get("hardware") or {}):
        purchased = await asyncio.to_thread(HW.purchased_spec, c, view["server"])
        report = HW.comparison_summary(purchased, view["server"]["hardware"])
        if report["result"] != "unknown":
            comparison = report
    return render(request, "server_detail.html", user, endpoint=endpoint, local_order=local_order,
                  comparison=comparison, vault_keys=_available_ssh_keys(user.id, endpoint), **view)


@app.post("/servers/{endpoint}/{name}/alias")
async def server_alias_save(endpoint: str, name: str, request: Request, user: User = Depends(require_user),
                            db: Session = Depends(get_db)):
    form = await form_csrf(request)
    client = _server_client(user, endpoint, name)
    if not limiter.check(f"server_alias:{user.id}:{endpoint}:{name}", 1, 3):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    await _read_service_view(A._owned_server_path, client, name)
    alias = str(form.get("alias") or "").strip()
    if len(alias) > 72 or any(ord(char) < 32 or ord(char) == 127 for char in alias):
        flash(request, T("别名须为单行，最多 72 个字符。"), "err")
    else:
        SA.save(db, user.id, endpoint, name, alias)
        db.commit()
        flash(request, T("已保存本地别名。") if alias else T("已清除本地别名。"))
    return redirect(f"/servers/{endpoint}/{name}")


def _confirmed_server_order(db, user, endpoint, name):
    return db.scalar(select(Order).where(Order.user_id == user.id, Order.endpoint == endpoint, Order.server_name == name,
                                         Order.kind == "order", Order.ovh_status == "delivered").order_by(Order.id.desc()))


@app.get("/servers/{endpoint}/{name}/comparison", response_class=HTMLResponse)
async def server_comparison(endpoint: str, name: str, request: Request, user: User = Depends(require_user),
                            db: Session = Depends(get_db)):
    client = _server_client(user, endpoint, name)
    if not limiter.check(f"server_comparison:{user.id}", 20, 60):
        raise HTTPException(429, T("请求过于频繁"))
    server = await _read_service_view(A.fetch_server_for_comparison, client, name)
    order = _confirmed_server_order(db, user, endpoint, name)
    purchased = await asyncio.to_thread(HW.purchased_spec, client, server, order)
    server["alias"] = SA.read(db, user.id, endpoint, [name]).get(name, "")
    measurement = HW.read_measurement(db, user.id, endpoint, name, server["ip"])
    db.commit()
    actual = measurement.get("hardware") or {}
    measured = HW.has_hardware(actual)
    observed = actual if measured else server["hardware"]
    result, states = HW.compare(purchased, observed, measured)
    rows = [{"label": HW.FIELDS[field], "purchased": HW.format_field(purchased, field),
             "registered": HW.format_field(server["hardware"], field), "actual": HW.format_field(actual, field),
             "state": states[field], "state_label": HW.ROW_STATES[states[field]],
             "gain": HW.field_gain(purchased, observed, field, states[field])} for field in HW.FIELDS]
    return render(request, "server_comparison.html", user, endpoint=endpoint, server=server, order=order,
                  purchased=purchased, measurement=measurement, measured=measured, rows=rows, result=result,
                  label=HW.RESULTS[result], network_rows=HW.network_rows(server, measurement))


@app.post("/servers/{endpoint}/{name}/measurements")
async def save_server_measurement(endpoint: str, name: str, request: Request, user: User = Depends(require_user),
                                  db: Session = Depends(get_db)):
    form = await form_csrf(request)
    client = _server_client(user, endpoint, name)
    if not limiter.check(f"server_measurement:{user.id}", 10, 60):
        raise HTTPException(429, T("操作过于频繁，请稍后再试"))
    server = await _read_service_view(A.fetch_server_for_comparison, client, name)
    order = _confirmed_server_order(db, user, endpoint, name)
    try:
        network = {k: str(form[k]).strip() for k in ("upload_mbps", "download_mbps", "test_peer") if str(form.get(k) or "").strip()}
        sample = HW.measurement_from_text(str(form.get("measurement") or ""), server["ip"], network)
        purchased = await asyncio.to_thread(HW.purchased_spec, client, server, order)
        HW.save_measurement(db, user.id, endpoint, name, sample, purchased)
        audit(request, user.id, "server_measurement", f"{endpoint}/{name}")
        flash(request, T("实测记录已保存。"))
    except HW.BadMeasurement as exc:
        flash(request, str(exc), "err")
    return redirect(f"/servers/{endpoint}/{name}/comparison")


server_actions_pending: set[tuple[str, str]] = set()


@app.post("/servers/{endpoint}/{name}/actions")
async def server_action(endpoint: str, name: str, request: Request, user: User = Depends(require_user)):
    form = await form_csrf(request)
    c = _server_client(user, endpoint, name)
    action = form.get("action")
    if action not in ("boot", "reboot", "install", "boot-restart"):
        raise HTTPException(400)
    target = f"/servers/{endpoint}/{name}"
    if action == "install" and form.get("advanced_install") == "yes":
        target = str(request.url_for("server_installation", endpoint=endpoint, name=name).include_query_params(
            system=str(form.get("system") or "")))
    if action == "install" and form.get("confirm_name") != name:
        flash(request, T("请输入页面显示的服务器名确认重装"), "err")
        return redirect(target)
    if not limiter.check(f"server_action:{user.id}:{endpoint}:{name}", 3, 60):
        flash(request, T("操作过于频繁，请稍后再试"), "err")
        return redirect(target)
    if action in ("install", "boot-restart") and not limiter.check(f"server_disruptive:{user.id}:{endpoint}:{name}", 1, 20):
        flash(request, T("操作过于频繁，请稍后再试"), "err")
        return redirect(target)
    service = (endpoint, name)
    if service in server_actions_pending:
        flash(request, T("这台服务器已有操作在提交，请稍后再试。"), "err")
        return redirect(target)
    server_actions_pending.add(service)
    try:
        if action == "boot":
            boot_id = _f(form, "boot_id", int, None)
            if boot_id is None:
                raise A.InvalidBoot()
            await asyncio.to_thread(A.change_server_boot, c, name, boot_id, form.get("rescue_key") or "")
            audit(request, user.id, "server_boot", f"{endpoint}/{name} bootId={boot_id}")
            flash(request, T("已保存下次启动方式"))
        elif action == "reboot":
            task_id = await asyncio.to_thread(A.request_server_reboot, c, name)
            audit(request, user.id, "server_reboot", f"{endpoint}/{name} task={task_id}")
            flash(request, T("已提交重启请求（OVH 任务 #{0}）", task_id) if task_id else T("已提交重启请求"))
        elif action == "boot-restart":
            current_boot, target_boot = (_f(form, field, int, None) for field in ("current_boot", "target_boot"))
            if current_boot is None or target_boot is None:
                raise A.InvalidBoot()
            task_id = await asyncio.to_thread(A.switch_boot_and_reboot, c, name, current_boot, target_boot,
                                              str(form.get("rescue_public_key") or "").strip())
            audit(request, user.id, "server_boot_restart", f"{endpoint}/{name} boot={target_boot} task={task_id}")
            flash(request, T("已保存启动项并提交重启（OVH 任务 #{0}）", task_id)
                  if task_id else T("已保存启动项并提交重启。"))
        else:
            system = form.get("system") or ""
            disk_group = _f(form, "install_group", int, None)
            task_id = await asyncio.to_thread(A.request_debian_install, c, name, system, form.get("install_key") or "",
                                              disk_group=disk_group, disk_revision=str(form.get("disk_revision") or ""),
                                              keep_other_groups=form.get("keep_other_groups") == "yes",
                                              storage_json=str(form.get("storage_json") or "").strip(),
                                              partition_scheme=str(form.get("partition_scheme") or ""))
            audit(request, user.id, "server_install", f"{endpoint}/{name} os={system} task={task_id}")
            flash(request, T("已提交重装请求（OVH 任务 #{0}）", task_id) if task_id else T("已提交重装请求"))
    except A.ServerNotFound:
        raise HTTPException(404) from None
    except A.InvalidBoot:
        flash(request, T("请选择这台服务器支持的启动方式"), "err")
    except A.InvalidPublicKey:
        flash(request, T("请粘贴一行有效的 OpenSSH 公钥"), "err")
    except A.InvalidRescueMode:
        flash(request, T("请先选择救援启动方式，再填写救援公钥"), "err")
    except A.BootChanged:
        flash(request, T("启动项已变化，请刷新页面后重新确认。"), "err")
    except A.RebootInProgress:
        flash(request, T("OVH 正在处理这台机器的重启任务，请等待完成。"), "err")
    except A.RescueMailMissing:
        flash(request, T("OVH 没有返回有效的联系邮箱，请填写救援 SSH 公钥。"), "err")
    except A.BootSavedRebootUnconfirmed:
        audit(request, user.id, "server_boot_restart_unconfirmed", f"{endpoint}/{name} boot={target_boot}")
        flash(request, T("启动项已保存，OVH 未确认重启结果。请先查看最近的 OVH 任务。"), "err")
    except A.InvalidInstallTemplate:
        flash(request, T("请选择这台服务器支持的 Debian 版本"), "err")
    except A.InvalidInstallStorage:
        flash(request, T("磁盘组与页面显示的配置有出入，请刷新后重新确认。"), "err")
    except IS.InvalidStorage as e:
        flash(request, str(e), "err")
    except A.InstallInProgress:
        flash(request, T("OVH 已有重装任务在处理，请查看安装进度。"), "err")
    except A.Denied:
        flash(request, T("OVH 密钥缺少此操作的权限"), "err")
    except Exception:
        audit(request, user.id, "server_action_unknown", f"{endpoint}/{name} {action}")
        flash(request, T("OVH 未确认操作结果，请核对当前状态和最近任务"), "err")
    finally:
        server_actions_pending.discard(service)
    return redirect(target)


# ---------------------------------------------------------------- admin
@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, user: User = Depends(require_admin), db: Session = Depends(get_db)):
    users = list(db.scalars(select(User).order_by(User.id)))
    counts = dict(db.execute(select(Task.user_id, func.count(Task.id)).group_by(Task.user_id)).all())
    running = {}
    for tid, r in manager.runners.items():
        uid = getattr(getattr(r, "t", None), "user_id", None)
        running[uid] = running.get(uid, 0) + 1
    audits = list(db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(100)))
    names = {u.id: u.username for u in users}
    feed_rows = []
    for f in hub.stats():
        info = LB.plan_info(f["endpoint"], E.SUBSIDIARIES.get(f["endpoint"], ["IE"])[0], f["plan"])
        feed_rows.append({**f, "name": info["name"] if info["known"] else "", "cpu": info["cpu"]})
    tracking_orders = db.scalar(select(func.count(Order.id)).where(Order.kind == "order", Order.track_state == "tracking")) or 0
    total_orders = db.scalar(select(func.count(Order.id)).where(Order.kind == "order")) or 0
    return render(request, "admin.html", user, users=users, counts=counts, running=running, audits=audits, names=names,
                  feeds=feed_rows, total_requests=hub.requests, tracking_orders=tracking_orders, total_orders=total_orders,
                  poll_savings=hub.savings(), rate_limited_count=hub.rate_limited_count)


@app.get("/healthz")
def healthz():
    return {"ok": True, "runners": len(manager.runners), "feeds": len(hub.feeds)}


# outermost: real client IP / https scheme from Cloudflare edges only (TRUST_CLOUDFLARE=1), per-request Secure cookies
app.add_middleware(CloudflareProxy, force_secure=config.COOKIE_SECURE)
