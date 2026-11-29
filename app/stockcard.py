"""Restock cards with OVH order links and an edit when matching stock sells out."""
from __future__ import annotations

import os

from .i18n import T, TDict, ljoin
from .telegram_message import ShareCard, TelegramCard

AV_TEXT = TDict({"1H-high": "1小时内有货 - 库存充足", "1H-low": "1小时内有货 - 低库存", "24H": "24小时内交付",
                 "72H": "72小时内交付", "240H": "约10天交付", "480H": "约20天交付", "comingSoon": "即将上架",
                 "unavailable": "无货", "unknown": "未知"})

# express order app + product pages per OVH subsidiary (checked live 2026-11; unknown -> generic English pages)
ORDER_HOST = {"ovh-eu": "https://order.eu.ovhcloud.com", "ovh-ca": "https://order.ca.ovhcloud.com", "ovh-us": "https://order.us.ovhcloud.com"}
ORDER_LOC = {"FR": "fr", "IE": "en-ie", "GB": "en-gb", "DE": "de", "ES": "es", "IT": "it", "NL": "nl", "PL": "pl", "PT": "pt",
             "MA": "ma", "SN": "sn", "TN": "tn", "CA": "en", "QC": "fr", "ASIA": "asia", "AU": "au", "SG": "sg", "IN": "in",
             "WS": "es", "US": "en"}
SITE_LOC = {"FR": "fr", "IE": "en-ie", "GB": "en-gb", "DE": "de", "ES": "es-es", "IT": "it", "NL": "nl", "PL": "pl", "PT": "pt",
            "MA": "fr-ma", "CA": "en-ca", "QC": "fr-ca", "ASIA": "asia", "AU": "en-au", "SG": "en-sg", "IN": "en-in"}


def _jsurl(v) -> str:
    """Minimal JSURL encoder (the format OVH's express order app reads from ?products=)."""
    if isinstance(v, dict):
        return "~(" + "~".join(f"{k}{_jsurl(x)}" for k, x in v.items()) + ")"
    if isinstance(v, list):
        return "~(" + "".join(_jsurl(x) for x in v) + ")"
    if isinstance(v, bool):
        return "~" + ("true" if v else "false")
    if isinstance(v, (int, float)):
        return "~" + str(v)
    s = "".join(c if c.isalnum() or c in "-_.*" else ("!" + c if c in "~'!()" else c if c == " " else
                                                      "*" + format(ord(c), "x").rjust(2, "0")) for c in str(v))
    return "~'" + s


def order_links(endpoint: str, subsidiary: str, plan_code: str, catalog_type: str, dc: str = "", region: str = "",
                duration: str = "P1M", pricing_mode: str = "default", os_code: str = "none_64.en") -> list[tuple[str, str]]:
    """[(button label, url)] — express order page with the plan (+ datacenter / region) preselected, then the product page.
    ORDER_LINK_AFF in .env (optional) is appended to every link as a query string (affiliate slot, e.g. "aff=xyz")."""
    sub = (subsidiary or "IE").upper()
    host = ORDER_HOST.get(endpoint, ORDER_HOST["ovh-eu"])
    loc = ORDER_LOC.get(sub, "en")
    cfg = [{"label": "dedicated_datacenter", "value": dc}] if dc else []
    if region:
        cfg.append({"label": "region", "value": region})
    if os_code:
        cfg.append({"label": "dedicated_os", "value": os_code})
    prod = {"planCode": plan_code, "productId": "baremetalServers" if catalog_type == "baremetalServers" else "eco",
            "pricingMode": pricing_mode or "default", "quantity": 1, "duration": duration or "P1M", "configuration": cfg}
    aff = os.environ.get("ORDER_LINK_AFF", "").strip().lstrip("?&")
    order = f"{host}/{loc}/express/{('?' + aff) if aff else ''}#/express/review?products={_jsurl([prod])}"
    if endpoint == "ovh-us":
        page = "https://us.ovhcloud.com/bare-metal/"
    else:
        sl = SITE_LOC.get(sub, "en")
        page = (f"https://eco.ovhcloud.com/{sl}/" if catalog_type != "baremetalServers" else f"https://www.ovhcloud.com/{sl}/bare-metal/")
    if aff:
        page += "?" + aff
    return [(T("立即下单（{0}）", sub), order), (T("OVH 官网产品页"), page)]


def _money(sym: str, v) -> str:
    return "–" if v is None else f"{sym}{v:,.2f}"


def _headline(name, sold_at):
    return T("已售罄 · {0}", name) if sold_at else T("补货 · {0}", name)


def notice(info: dict, sold_at: str | None = None) -> tuple[TelegramCard, str, list[list[dict]]]:
    """info: name, cpu, memory, storage, dc, city, availability, sym, price, setup, cny_price, mode, task, detected,
    links=[(label,url)]. -> (Telegram card, plain text, inline keyboard)"""
    title = T("OVH 补货通知")
    name = info.get("name") or T("独立服务器")
    head = T("{0} 补货了", info.get("name") or "") + (T("（{0}）", info["mode"]) if info.get("mode") else "")
    av = info.get("availability") or "unknown"
    price = _money(info.get("sym", "€"), info.get("price"))
    monthly = (T("{0}/月", price) if info.get("price") is not None else "–") + (T("（{0}）", info["cny_price"]) if info.get("cny_price") else "")
    setup = T("免费") if info.get("setup") == 0 else _money(info.get("sym", "€"), info.get("setup"))
    dc = info.get("dc") or ""
    rows = [
        (T("产品"), (info.get("name") or "") + (f" | {info['cpu']}" if info.get("cpu") else "")),
        ("CPU", info.get("cpu") or "–"),
        (T("内存"), info.get("memory") or "–"),
        (T("存储"), info.get("storage") or "–"),
        (T("机房"), dc.lower() + (T("（{0}）", info["city"]) if info.get("city") else "")),
        *([(T("其他有货机房"), info["others"])] if info.get("others") else []),
        (T("库存"), AV_TEXT.get(av, av)),
        (T("价格"), monthly),
        (T("安装费"), setup),
    ]
    if info.get("cart"):
        rows.append((None, str(info["cart"]).strip()))
    tail = []
    if info.get("task"):
        tail.append((None, info["task"]))
    tail.append((T("检测时间"), info.get("detected") or ""))
    sep = T("：")
    body_plain = [head, ""] + [f"{k}{sep}{v}" if k else str(v) for k, v in rows] + [""] + [f"{k}{sep}{v}" if k else str(v) for k, v in tail]
    context = ljoin("\n", [part for part in (
        ljoin(" · ", [part for part in (info.get("task"), info.get("mode")) if part]),
        T("检测时间：{0}", info["detected"]) if info.get("detected") else "",
    ) if part])
    location = " · ".join(part for part in (dc.upper(), info.get("city")) if part)
    availability = AV_TEXT.get(av, av)
    hardware = (("CPU", info.get("cpu") or "–"), (T("内存"), info.get("memory") or "–"),
                (T("存储"), info.get("storage") or "–"))
    fields = (
        (T("机房"), location),
        (T("库存"), availability),
        (T("价格"), monthly),
        (T("安装费"), setup),
        *hardware,
        (T("其他有货机房"), info.get("others") or ""),
    )
    share = None
    if public_model := info.get("public_model"):
        share = ShareCard(_headline(public_model, sold_at), (
            (T("机房"), location), (T("库存"), T("售罄") if sold_at else availability),
            (T("价格"), monthly), (T("安装费"), setup), *hardware,
        ), sample=bool(info.get("sample")))
    card = TelegramCard(_headline(name, sold_at), fields, (info["cart"],) if info.get("cart") else (), context, share)
    if sold_at:
        plain = "\n".join([title, *body_plain, "", T("已被抢完：{0}", sold_at)])
        kb: list[list[dict]] = []
    else:
        plain = "\n".join([title, *body_plain])
        kb = [[{"text": lab, "url": url}] for lab, url in (info.get("links") or [])]
    return card, plain, kb


def render(info: dict, sold_at: str | None = None) -> tuple[str, str, list[list[dict]]]:
    card, plain, keyboard = notice(info, sold_at)
    return card.render(sold_at=sold_at or ""), plain, keyboard
