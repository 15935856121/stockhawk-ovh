"""After a real order: follow it on OVH until the server is delivered (or a timeout), then compare the delivered
hardware with the official catalog configuration. Sends 付款通知 / 交付通知 (with a congratulation if the
machine is better than the spec). Read-only GET calls; state lives in the orders table, so it survives restarts."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging

from sqlalchemy import select

from . import ovh_engine as E
from . import specs as S
from .account import fetch_public_bandwidth
from .catalog import get_catalog
from .db import SessionLocal
from .models import Order, Task, User, utcnow
from .notify import send as notify_send
from .order_watch import watch as watch_account_orders
from .service_watch import watch as watch_services
from . import fx as FX
from .catalog import cur_symbol
from .i18n import T, TDict, lang_scope, ljoin
from .telegram_message import ShareCard, TelegramCard

log = logging.getLogger("tracker")
TICK = 30                    # s between scans
FAST_FOR = dt.timedelta(hours=2)
FAST, SLOW = dt.timedelta(minutes=2), dt.timedelta(minutes=10)
TIMEOUT = dt.timedelta(days=14)
NO_SERVER_GRACE = dt.timedelta(hours=2)   # order says delivered but no server visible: give up linking after this
PER_TICK = 6
CANCELLED = {"cancelled", "cancelling"}
STATUS_CN = TDict({"cancelled": "已取消", "cancelling": "取消中", "checking": "核查中", "delivered": "已交付", "delivering": "交付中",
             "documentsRequested": "需提交资料", "notPaid": "未付款", "unknown": "未知", "expired": "已过期"})


def _detail(o: Order) -> dict:
    try:
        return json.loads(o.detail or "{}")
    except Exception:
        return {}


def _order_amount(o: Order) -> str:
    if o.price_with_tax is None:
        return ""
    d = _detail(o)
    code = FX.currency_for(d.get("subsidiary"), code=d.get("currency"))
    c = FX.cny(o.price_with_tax, code, wait=True)
    return f"{cur_symbol(code)}{o.price_with_tax:.2f}" + (T("（{0}）", c) if c else "")


def _notified(o: Order, what: str) -> bool:
    return what in (o.notified or "").split(",")


def _mark(o: Order, what: str) -> None:
    s = {x for x in (o.notified or "").split(",") if x}
    s.add(what)
    o.notified = ",".join(sorted(s))


def find_server(c, o: Order) -> str | None:
    """Resolve a single dedicated server named in the order and visible to the account."""
    names = set(c.get("/dedicated/server") or [])
    matches = set()
    for did in (c.get(f"/me/order/{o.order_id}/details") or [])[:20]:
        d = c.get(f"/me/order/{o.order_id}/details/{did}")
        dom = (d.get("domain") or "").strip()
        if dom in names:
            matches.add(dom)
    return next(iter(matches)) if len(matches) == 1 else None


def requeue_unverified_deliveries() -> int:
    """Recheck older records that used a provisional delivery status or a guessed server."""
    count = 0
    with SessionLocal.begin() as db:
        orders = db.scalars(select(Order).where(Order.kind == "order",
                                                Order.track_state.in_(("tracking", "delivered"))))
        for o in orders:
            try:
                spec = json.loads(o.spec_json or "{}")
            except ValueError:
                spec = {}
            guessed = isinstance(spec, dict) and spec.get("linkedBy") in ("开通时间匹配", "Matched by provisioning time")
            premature = o.track_state == "delivered" and o.ovh_status != "delivered"
            if not (guessed or premature):
                continue
            o.server_name, o.spec_json, o.delivered_at = "", "", None
            o.track_state = "tracking"
            o.status = "paid" if o.paid_at else "ordered"
            o.next_check = utcnow()
            o.notified = ",".join(x for x in (o.notified or "").split(",") if x and x != "delivered")
            count += 1
    return count


def official_for(o: Order) -> tuple[dict | None, list[dict]]:
    d = _detail(o)
    endpoint, sub = o.endpoint or "ovh-eu", d.get("subsidiary") or "IE"
    cats = []
    for ct in ([d.get("ctype")] if d.get("ctype") else []) + ["eco", "baremetalServers"]:
        if ct and ct not in [x[0] for x in cats]:
            try:
                cats.append((ct, get_catalog(endpoint, sub, ct)))
            except Exception:
                pass
    for _, cat in cats:
        if o.plan_code in cat["plans"]:
            return S.official(cat, o.plan_code, o.memory, o.storage), [c for _, c in cats]
    for _, cat in cats:   # retired plan code -> successor
        off = S.official(cat, o.plan_code, o.memory, o.storage)
        if off:
            return off, [c for _, c in cats]
    return None, [c for _, c in cats]


def check_order(order_id: int) -> dict:
    """One tracking step for one order (blocking). Returns a small result dict for tests/logging."""
    with SessionLocal() as db:
        row = db.execute(select(User.lang).join(Order, Order.user_id == User.id).where(Order.id == order_id)).first()
    with lang_scope(row[0] if row else None):
        return _check_order(order_id)


def _check_order(order_id: int) -> dict:
    from .worker import load_creds
    with SessionLocal() as db:
        o = db.get(Order, order_id)
        if not o or o.kind != "order" or not o.order_id:
            return {"skip": True}
        now = utcnow()
        age = now - (o.ts or now)
        task = db.get(Task, o.task_id) if o.task_id else None
        label = T("任务 #{0} {1}", o.task_id, task.name) if task and task.name else (T("任务 #{0}", o.task_id) if o.task_id else "")
        endpoint = o.endpoint or (task.endpoint if task else "ovh-eu")
        creds = load_creds(o.user_id, endpoint)
        if not creds:
            o.next_check = now + dt.timedelta(minutes=30)
            db.commit()
            return {"nocreds": True}
        c = E.make_client(endpoint, *creds, timeout=(5, 20))
        res = {}
        try:
            st = c.get(f"/me/order/{o.order_id}/status")
        except Exception as e:
            log.info("track %s status: %s", o.order_id, type(e).__name__)
            o.next_check = now + SLOW
            db.commit()
            return {"error": type(e).__name__}
        changed = st != o.ovh_status
        o.ovh_status = str(st)
        res["status"] = st
        from .labels import plan_info
        _pi = plan_info(o.endpoint or "ovh-eu", "IE", o.plan_code or "")
        _nm = f"{_pi['name']} [{o.plan_code}]" if _pi["known"] else o.plan_code
        desc = f"{_nm} {E.dc_label(o.dc)}" if o.dc else _nm
        model = _pi["name"] if _pi["known"] else o.plan_code
        region = (T("机房"), E.dc_label(o.dc) if o.dc else "")
        order_fields = ((T("订单号"), f"#{o.order_id}"), region)
        amount = ""
        if st in E.PAID and not o.paid_at:
            o.paid_at = now
        if st in E.PAID and not _notified(o, "paid"):
            _mark(o, "paid")
            o.status = "paid" if st != "delivered" else "delivered"
            amount = _order_amount(o)
            state = STATUS_CN.get(st, st)
            lines = (label, desc, T("首期含税：{0}", amount) if amount else "", T("OVH 状态：{0}", state))
            notify_send(o.user_id, "ORDER_PAID", ljoin("\n", [x for x in lines if x]),
                        title=T("订单 #{0} 已付款", o.order_id), link=o.url or None,
                        card=TelegramCard(T("已付款 · {0}", model), order_fields + (
                            (T("首期含税"), amount), (T("OVH 状态"), state),
                        ), context=label, share=ShareCard(T("已付款 · {0}", model), (region,)) if _pi["known"] else None))
            res["notified_paid"] = True
        if st in CANCELLED:
            o.track_state, o.status = "cancelled", "cancelled"
            db.commit()
            return res
        server, spec = None, None
        if st == "delivered":
            o.status = "delivered"
            o.delivered_at = o.delivered_at or now
            try:
                server = find_server(c, o)
            except Exception as e:
                if "granted" in str(e).lower() or "403" in str(e):
                    res["no_server_right"] = True
                else:
                    log.info("track %s servers: %s", o.order_id, type(e).__name__)
            if server:
                try:
                    srv = c.get(f"/dedicated/server/{server}")
                    hw = c.get(f"/dedicated/server/{server}/specifications/hardware")
                except Exception:
                    srv, hw = None, None
                if hw:
                    off, cats = official_for(o)
                    act = S.actual(hw, srv)
                    cmp_ = S.compare(off, act, S.cpu_scores(cats))
                    spec = {"official": off, "actual": act, "server": server, "linkedBy": T("订单明细"), **cmp_,
                            "serverState": (srv or {}).get("state"), "ip": (srv or {}).get("ip"),
                            "publicBandwidth": fetch_public_bandwidth(c, server)}
        if st == "delivered" and (spec or now - o.delivered_at >= NO_SERVER_GRACE):
            o.track_state = "delivered"
            if spec:
                o.server_name, o.spec_json = spec["server"], json.dumps(spec, ensure_ascii=False, default=str)
            if not _notified(o, "delivered"):
                _mark(o, "delivered")
                amount = amount or _order_amount(o)
                lines = [x for x in (label, T("{0} · 订单 #{1}", desc, o.order_id), T("首期含税：{0}", amount) if amount else "") if x]
                title = T("服务器已交付 {0}", spec['server']) if spec else T("订单 #{0} 已交付", o.order_id)
                fields = order_fields + ((T("首期含税"), amount),)
                share_fields = [region]
                notes = []
                if spec:
                    lines += [T("OVH 硬件记录：{0}", spec['actual']['text'])]
                    hardware = (T("OVH 硬件记录"), spec["actual"]["text"])
                    fields += ((T("服务器"), spec["server"]), ("IP", spec.get("ip") or ""), hardware)
                    share_fields.append(hardware)
                    bandwidth = spec.get("publicBandwidth") or {}
                    upload, download = bandwidth.get("bandwidthOut"), bandwidth.get("bandwidthIn")
                    if upload or download:
                        lines += [T("OVH 公网限速：上行 {0} · 下行 {1}", upload or T("未知"), download or T("未知"))]
                        network = (T("OVH 登记带宽"), T("上行 {0} · 下行 {1}", upload or T("未知"), download or T("未知")))
                        fields += (network,)
                        share_fields.append(network)
                    if spec.get("official"):
                        lines += [T("官方配置：{0}", spec['official']['text'])]
                        catalog = (T("目录配置"), spec["official"]["text"])
                        fields += (catalog,)
                        share_fields.append(catalog)
                    if spec.get("ip"):
                        lines += [T("IP：{0}", spec['ip'])]
                    if spec["lottery"]:
                        lines += [T("OVH 记录显示升级"), *("  · " + u for u in spec["upgrades"])]
                        notes.append(ljoin("\n", [T("OVH 记录显示升级"), *spec["upgrades"]]))
                elif res.get("no_server_right"):
                    notes.append(T("当前密钥没有查看服务器的权限，请在「订单记录」按提示重新授权。"))
                    lines += notes
                notify_send(o.user_id, "DELIVERED", ljoin("\n", lines), title=title, data={"orderId": o.order_id, "spec": spec},
                            card=TelegramCard(T("已交付 · {0}", model), fields, tuple(notes), label,
                                              ShareCard(T("已交付 · {0}", model), tuple(share_fields)) if _pi["known"] else None))
                res["notified_delivered"] = True
            res["delivered"] = True
        elif st != "delivered" and age > TIMEOUT:
            o.track_state = "timeout"
        else:
            o.next_check = now + (FAST if age < FAST_FOR else SLOW)
        db.commit()
        res["changed"] = changed
        return res


class Tracker:
    def __init__(self):
        self.task: asyncio.Task | None = None
        self.account_task: asyncio.Task | None = None
        self.service_task: asyncio.Task | None = None
        self.running: set[int] = set()

    def start(self):
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self._loop(), name="tracker")
            self.account_task = asyncio.create_task(watch_account_orders(), name="order-watch")
            self.service_task = asyncio.create_task(watch_services(), name="service-watch")

    async def stop(self):
        loop = asyncio.get_running_loop()
        tasks = [task for task in (self.task, self.account_task, self.service_task) if task and task.get_loop() is loop]
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.task = self.account_task = self.service_task = None

    async def _loop(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("tracker tick")
            await asyncio.sleep(TICK)

    async def tick(self) -> int:
        now = utcnow()
        with SessionLocal() as db:
            ids = list(db.scalars(select(Order.id).where(Order.kind == "order", Order.track_state == "tracking",
                                                         (Order.next_check.is_(None)) | (Order.next_check <= now))
                                  .order_by(Order.next_check).limit(PER_TICK)))
        ids = [i for i in ids if i not in self.running]
        for i in ids:
            self.running.add(i)
        try:
            await asyncio.gather(*(asyncio.to_thread(check_order, i) for i in ids), return_exceptions=True)
        finally:
            for i in ids:
                self.running.discard(i)
        return len(ids)


tracker = Tracker()
