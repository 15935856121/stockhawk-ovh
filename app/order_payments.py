"""An explicit, durable one-shot payment request for an existing OVH order."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from itsdangerous import BadData, URLSafeTimedSerializer
from ovh import exceptions as oe
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import account as A
from .db import SessionLocal
from .i18n import T
from .models import AppSetting, Order, utcnow
from .security import SESSION_SECRET

_confirmations = URLSafeTimedSerializer(SESSION_SECRET, salt="ovh-order-payment-v1")


class PaymentUnavailable(ValueError):
    pass


def _amount(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() and result >= 0 else None


def _valid_until(value):
    if not value:
        return True
    try:
        stamp = dt.datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=dt.timezone.utc)
        return stamp > dt.datetime.now(dt.timezone.utc)
    except (TypeError, ValueError):
        return False


def _method_choices(c, root, endpoint):
    if endpoint == "ovh-us":
        rows = A._soft(c, root + "/availablePaymentMethod", []) or []
        return [{"key": f"method:{item['id']}", "kind": "method", "id": item["id"],
                 "type": item["type"], "label": item["type"]}
                for item in rows if type(item.get("id")) is int and item["id"] > 0 and item.get("type")]
    result = A._soft(c, root + "/paymentMethods", {}) or {}
    registered = {value for value in result.get("registered") or [] if type(value) is int and value > 0}
    rows = result.get("paymentMethods") or []
    if not rows:
        rows = [A._soft(c, f"/me/payment/method/{method_id}", {}) or {}
                for method_id in sorted(registered)[:20]]
    return [{"key": f"method:{item['paymentMethodId']}", "kind": "method", "id": item["paymentMethodId"],
             "type": item.get("paymentType") or "", "label": item.get("label") or item.get("paymentType") or ""}
            for item in rows if type(item.get("paymentMethodId")) is int and item["paymentMethodId"] > 0
            and (not registered or item["paymentMethodId"] in registered) and item.get("status") == "VALID"
            and _valid_until(item.get("expirationDate"))]


def _balance_choices(c, amount, currency):
    choices = []
    for name in (A._soft(c, "/me/credit/balance", []) or [])[:20]:
        balance = A._soft(c, "/me/credit/balance/" + quote(name, safe=""), {}) or {}
        price = balance.get("amount") or {}
        value = _amount(price.get("value"))
        if balance.get("usable") is True and price.get("currencyCode") == currency and value is not None and value >= amount:
            choices.append({"key": f"balance:{name}", "kind": "balance", "id": name, "type": "",
                            "label": balance.get("balanceName") or name})
    return choices


def _receipt_key(endpoint, account, order_id):
    identity = json.dumps([endpoint, account, order_id], separators=(",", ":"))
    return "ovh-pay:" + hashlib.sha256(identity.encode()).hexdigest()[:52]


def _check_local(db, key, user_id, endpoint, order_id):
    if db.get(AppSetting, key):
        raise PaymentUnavailable(T("已有付款请求记录，请到 OVH 核对订单状态。"))
    order = db.scalar(select(Order).where(Order.user_id == user_id, Order.endpoint == endpoint,
                                          Order.order_id == str(order_id), Order.kind == "order").order_by(Order.id.desc()))
    if order and order.status == "ordered" and order.ts and utcnow() - order.ts < dt.timedelta(minutes=2):
        try:
            auto = json.loads(order.detail or "{}").get("payMode") == "pay"
        except (ValueError, AttributeError):
            auto = False
        if auto:
            raise PaymentUnavailable(T("这笔订单正在确认自动付款结果，请稍后刷新。"))


def payment_quote(c, user_id, endpoint, order_id):
    # OVH payment calls use an isolated client and never follow a redirect.
    session = getattr(c, "_session", None)
    if session is not None:
        session.max_redirects = 0
    root = f"/me/order/{order_id}"
    if A._get(c, root + "/status") != "notPaid":
        raise PaymentUnavailable(T("OVH 当前未将这笔订单标为待付款。"))
    order = A._get(c, root) or {}
    if str(order.get("orderId")) != str(order_id) or not _valid_until(order.get("expirationDate")):
        raise PaymentUnavailable(T("订单已过期或无法核对，请到 OVH 查看。"))
    price = order.get("priceWithTax") or {}
    amount, currency = _amount(price.get("value")), price.get("currencyCode")
    account = (A._get(c, "/me") or {}).get("nichandle")
    if amount is None or not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency) or not account:
        raise PaymentUnavailable(T("OVH 未返回完整的账户、含税金额或币种。"))
    key = _receipt_key(endpoint, account, order_id)
    with SessionLocal() as db:
        _check_local(db, key, user_id, endpoint, order_id)
    choices = _method_choices(c, root, endpoint) + _balance_choices(c, amount, currency)
    snapshot = {"user": user_id, "endpoint": endpoint, "order": order_id, "account": account,
                "amount": format(amount, "f"), "currency": currency, "choices": choices}
    return {**snapshot, "confirmation": _confirmations.dumps(snapshot), "expires": order.get("expirationDate")}


def submit_payment(c, user_id, endpoint, order_id, token, selected):
    try:
        shown = _confirmations.loads(token, max_age=300)
    except BadData:
        raise PaymentUnavailable(T("付款确认已失效，请刷新后重新核对。")) from None
    if (shown.get("user"), shown.get("endpoint"), shown.get("order")) != (user_id, endpoint, order_id):
        raise PaymentUnavailable(T("付款确认与当前账户或订单不一致。"))
    current = payment_quote(c, user_id, endpoint, order_id)
    if (current["account"], Decimal(current["amount"]), current["currency"]) != (shown["account"], Decimal(shown["amount"]), shown["currency"]):
        raise PaymentUnavailable(T("OVH 账户、金额或币种已变化，请重新确认。"))
    choice = next((item for item in shown["choices"] if item["key"] == selected), None)
    if not choice or choice not in current["choices"]:
        raise PaymentUnavailable(T("所选付款方式已变化或余额不足，请重新确认。"))
    key = _receipt_key(endpoint, current["account"], order_id)
    with SessionLocal() as db:
        _check_local(db, key, user_id, endpoint, order_id)
        db.add(AppSetting(key=key, value="pending"))
        try:
            db.commit()
        except IntegrityError:
            raise PaymentUnavailable(T("已有付款请求记录，请到 OVH 核对订单状态。")) from None
    path = f"/me/order/{order_id}"
    if choice["kind"] == "balance":
        path += "/balance"
        payload = {"balanceName": choice["id"]}
    else:
        path += "/pay"
        method = {"id": choice["id"]}
        if endpoint == "ovh-us":
            method["type"] = choice["type"]
        payload = {"paymentMethod": method}
    try:
        c.post(path, **payload)
    except (oe.BadParametersError, oe.Forbidden, oe.NotGrantedCall, oe.InvalidKey, oe.InvalidCredential,
            oe.ResourceNotFoundError, oe.ResourceExpiredError):
        with SessionLocal() as db:
            receipt = db.get(AppSetting, key)
            if receipt:
                db.delete(receipt)
                db.commit()
        raise PaymentUnavailable(T("OVH 拒绝了付款请求，请核对订单和支付权限。")) from None
    except Exception:
        raise PaymentUnavailable(T("付款结果暂无法确认，请到 OVH 核对订单，避免再次付款。")) from None
    with SessionLocal() as db:
        receipt = db.get(AppSetting, key)
        receipt.value = "submitted"
        db.commit()
