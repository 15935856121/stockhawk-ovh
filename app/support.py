"""OVH support tickets for the selected account."""
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

from . import account as A
from . import ovh_views as OV
from .i18n import T, TDict

PAGE_SIZE = 20
CATEGORIES = TDict({"assistance": "咨询协助", "billing": "账单问题", "incident": "故障事件"})
PRODUCTS = TDict({"dedicated": "独立服务器", "vps": "VPS", "publiccloud": "公有云", "domain": "域名", "network": "网络"})
CHAT_REGIONS = {"ovh-eu": "EU", "ovh-ca": "CA"}
CHAT_PRODUCTS = frozenset({"dedicated", "vps"})
CHAT_URL = "https://agent-chat.ovhcloud.com/sn_va_web_client_app_embed.do"


class InvalidTicket(ValueError):
    pass


def list_tickets(c, page, status, subject):
    params = {"page": page, "pageSize": PAGE_SIZE}
    if status:
        params["status"] = status
    if subject:
        params["subject"] = subject
    ids, error = OV._read(c, "/support/tickets", **params)
    ids = [i for i in (ids or []) if type(i) is int and i > 0][:PAGE_SIZE]

    def get(ticket_id):
        row, _ = OV._read(c, f"/support/tickets/{ticket_id}")
        return row

    with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
        rows = list(pool.map(get, ids))
    return {"tickets": {"rows": sorted(filter(None, rows), key=lambda row: row.get("updateDate") or "", reverse=True),
                        "failed": rows.count(None), "error": error}, "more": len(ids) == PAGE_SIZE}


def ticket_detail(c, ticket_id):
    root = f"/support/tickets/{ticket_id}"
    ticket, error = OV._read(c, root)
    if error:
        return {"error": error}
    messages, history_error = OV._read(c, root + "/messages")
    return {"ticket": ticket, "messages": sorted(messages or [], key=lambda msg: msg.get("creationDate") or ""),
            "history_error": history_error}


def _text(value, length, message):
    if not value or len(value) > length:
        raise InvalidTicket(message)
    return value


def _post(c, path, **params):
    try:
        return c.post(path, **params)
    except Exception as exc:
        if A._is_denied(exc):
            raise A.Denied() from None
        raise


def official_chat(c, endpoint, product):
    if endpoint not in CHAT_REGIONS or product not in CHAT_PRODUCTS:
        raise InvalidTicket(T("请选择当前区域支持的在线客服。"))
    me = A._get(c, "/me") or {}
    if not (me.get("nichandle") or me.get("customerCode")):
        raise InvalidTicket(T("OVH 未返回可用的客户编号。"))
    response = _post(c, "/auth/token") or {}
    token = response.get("token")
    if not isinstance(token, str) or not token or len(token) > 8192 or any(char.isspace() for char in token):
        raise InvalidTicket(T("OVH 未返回有效的聊天会话。"))
    params = {
        "session_id": token, "queue": product, "region": CHAT_REGIONS[endpoint],
        "language": "en", "requester_session_language": "en", "branding_key": "adrielly",
        "live_agent_only": "false", "skip_load_history": "false",
    }
    return CHAT_URL + "?" + urlencode({f"sysparm_{key}": value for key, value in params.items()})


def create_ticket(c, subject, body, category, product, service_name):
    if category not in CATEGORIES or (product and product not in PRODUCTS) or len(service_name) > 253:
        raise InvalidTicket(T("请选择有效的工单类别和产品。"))
    params = {"subject": _text(subject, 160, T("工单标题需要 1 至 160 个字符。")),
              "body": _text(body, 8000, T("工单正文需要 1 至 8000 个字符。")), "category": category}
    if product:
        params["product"] = product
    if service_name:
        params["serviceName"] = service_name
    return (_post(c, "/support/tickets/create", **params) or {}).get("ticketId")


def change_ticket(c, ticket_id, action, body=""):
    if action not in ("reply", "close", "reopen"):
        raise InvalidTicket(T("请选择有效的工单操作。"))
    root = f"/support/tickets/{ticket_id}"
    ticket = A._get(c, root) or {}
    if not ticket:
        raise InvalidTicket(T("找不到这张工单。"))
    if action == "reopen" and ticket.get("state") != "closed":
        raise InvalidTicket(T("只有已关闭的工单才能重开。"))
    if action == "reply" and ticket.get("state") == "closed":
        raise InvalidTicket(T("请先重开工单再回复。"))
    if action == "close" and not ticket.get("canBeClosed"):
        raise InvalidTicket(T("OVH 当前不允许关闭这张工单。"))
    params = {} if action == "close" else {"body": _text(body, 8000, T("工单正文需要 1 至 8000 个字符。"))}
    _post(c, f"{root}/{action}", **params)
