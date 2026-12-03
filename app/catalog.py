"""Public OVH catalog: fetched once per (endpoint, subsidiary, type), slimmed, cached on disk + memory."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time

import httpx

from .config import CACHE_DIR, CATALOG_TTL
from . import ovh_engine as E
from .i18n import T, tr

_mem: dict[tuple, dict] = {}
_locks: dict[tuple, threading.Lock] = {}
_glock = threading.Lock()
UA = "ovh-sniper-web/1.0"
log = logging.getLogger("catalog")
_fail_until: dict[tuple, float] = {}


SLIM_VERSION = 2   # v2: pricings for default/upfront12/upfront24 + product technical blobs (official specs)
MODES = ("default", "upfront12", "upfront24")


def _tech(prod: dict | None) -> dict:
    return ((prod or {}).get("blobs") or {}).get("technical") or {}


def _slim(raw: dict) -> dict:
    plans = {}
    for p in raw.get("plans") or []:
        pc = p.get("planCode")
        if not pc:
            continue
        plans[pc] = {
            "planCode": pc,
            "invoiceName": p.get("invoiceName") or pc,
            "product": p.get("product"),
            "pricings": [x for x in (p.get("pricings") or []) if x.get("mode") in MODES][:12],
            "configurations": p.get("configurations") or [],
            "addonFamilies": p.get("addonFamilies") or [],
        }
    used = {a for p in plans.values() for f in p["addonFamilies"] for a in (f.get("addons") or [])}
    addons = {}
    for a in raw.get("addons") or []:
        if a.get("planCode") in used:
            addons[a["planCode"]] = {"invoiceName": a.get("invoiceName"), "product": a.get("product"),
                                     "pricings": [x for x in (a.get("pricings") or []) if x.get("mode") in MODES][:8]}
    want = {p["product"] for p in plans.values()} | {a["product"] for a in addons.values()}
    products = {}
    for pr in raw.get("products") or []:
        t = _tech(pr)
        if pr.get("name") in want and t:
            products[pr["name"]] = {k: t[k] for k in ("server", "memory", "storage", "bandwidth") if k in t}
    loc = raw.get("locale") or {}
    return {"v": SLIM_VERSION, "fetched": time.time(), "currency": loc.get("currencyCode") or "EUR",
            "plans": plans, "addons": addons, "products": products}


def _valid(snapshot):
    return (isinstance(snapshot, dict) and snapshot.get("v") == SLIM_VERSION
            and isinstance(snapshot.get("plans"), dict) and isinstance(snapshot.get("fetched"), (float, int)))


def _read_disk_if_valid(path):
    try:
        with open(path, encoding="utf-8") as source:
            snapshot = json.load(source)
    except (OSError, ValueError):
        return None
    return snapshot if _valid(snapshot) else None


def get_catalog(endpoint: str, subsidiary: str, ctype: str, refresh: bool = False, max_age: float | None = None) -> dict:
    if endpoint not in E.ENDPOINTS:
        raise ValueError("unknown endpoint")
    if ctype not in E.CATALOG_TYPES:
        raise ValueError("unknown catalog type")
    subsidiary = "".join(ch for ch in subsidiary.upper() if ch.isalpha())[:6] or "IE"
    key = (endpoint, subsidiary, ctype)
    ttl = CATALOG_TTL if max_age is None else min(CATALOG_TTL, max_age)
    with _glock:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        cur = _mem.get(key)
        path = os.path.join(CACHE_DIR, f"{endpoint}_{subsidiary}_{ctype}.json")
        stale = cur if _valid(cur) else _read_disk_if_valid(path)
        now = time.time()
        if stale is not None and not refresh:
            _mem[key] = stale
            if now - stale["fetched"] < ttl or _fail_until.get(key, 0) > now:
                return stale
        url = f"{E.ENDPOINTS[endpoint]}/order/catalog/public/{ctype}"
        try:
            response = httpx.get(url, params={"ovhSubsidiary": subsidiary},
                                 timeout=httpx.Timeout(25.0, connect=6.0), headers={"User-Agent": UA})
            response.raise_for_status()
            raw = response.json()
            if not isinstance(raw, dict) or not isinstance(raw.get("plans"), list):
                raise ValueError("Invalid OVH catalog format")
            data = _slim(raw)
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, KeyError) as exc:
            if stale is None or refresh:
                raise
            log.warning("Using cached %s/%s/%s catalog after %s", endpoint, subsidiary, ctype, type(exc).__name__)
            _fail_until[key] = time.time() + 60
            return stale
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as target:
            json.dump(data, target)
        os.replace(tmp, path)
        _mem[key] = data
        _fail_until.pop(key, None)
        return data


def peek(endpoint: str, subsidiary: str, ctype: str) -> dict | None:
    """Cached catalog (memory, then disk, any age) without ever hitting the network. For display labels."""
    subsidiary = "".join(ch for ch in (subsidiary or "").upper() if ch.isalpha())[:6] or "IE"
    key = (endpoint, subsidiary, ctype)
    cur = _mem.get(key)
    if _valid(cur):
        return cur
    path = os.path.join(CACHE_DIR, f"{endpoint}_{subsidiary}_{ctype}.json")
    data = _read_disk_if_valid(path)
    if data is not None:
        _mem[key] = data
    return data


def cur_symbol(code: str) -> str:
    return {"EUR": "€", "USD": "$", "CAD": "C$", "GBP": "£", "PLN": "zł", "AUD": "A$", "SGD": "S$", "INR": "₹"}.get(code, code + " ")


def plan_summaries(cat: dict, q: str = "") -> list[dict]:
    q = (q or "").strip().lower()
    out = []
    sym = cur_symbol(cat.get("currency", "EUR"))
    for pc, p in cat["plans"].items():
        name = p["invoiceName"]
        if q and q not in name.lower() and q not in pc.lower():
            continue
        mo, setup = E.monthly_and_setup(p)
        out.append({"planCode": pc, "name": name, "monthly": mo, "setup": setup,
                    "label": T("{0}  [{1}]  {2}/月", name, pc, E.fmt_price(mo, sym)), "dcs": E.allowed_dcs(p)})
    out.sort(key=lambda x: (x["name"].split(" |")[0], x["planCode"]))
    return out


def find_plan_successors(cat: dict, plan_code: str, label: str = "") -> list[dict]:
    from .labels import split_invoice

    stem = re.sub(r"-v[0-9]+$", "", plan_code, flags=re.I)
    series = re.compile(re.escape(stem) + r"(?:-v([0-9]+))?", re.I)
    model = split_invoice(label)[0].casefold()
    candidates = []
    for code, plan in cat.get("plans", {}).items():
        if code == plan_code:
            continue
        match = series.fullmatch(code)
        invoice = plan.get("invoiceName") or code
        if match or (model and split_invoice(invoice)[0].casefold() == model):
            version = re.search(r"-v([0-9]+)$", code, re.I)
            monthly, _ = E.monthly_and_setup(plan)
            candidates.append((int(version[1]) if version else 0, {
                "planCode": code, "invoiceName": invoice, "monthly": monthly,
                "currency": cur_symbol(cat.get("currency") or "EUR"),
            }))
    candidates.sort(key=lambda item: (-item[0], item[1]["planCode"]))
    return [item for _, item in candidates[:5]]


def plan_detail(cat: dict, plan_code: str) -> dict | None:
    p = cat["plans"].get(plan_code)
    if not p:
        return None
    sym = cur_symbol(cat.get("currency", "EUR"))
    fams = {}
    defaults = E.default_addons(p)
    for fam in p["addonFamilies"]:
        name = fam.get("name")
        items = []
        for code in fam.get("addons") or []:
            a = cat["addons"].get(code) or {}
            mo, setup = E.monthly_and_setup(a)
            frag = E.strip_plan_suffix(code, plan_code) if name in ("memory", "storage") else code
            label = (E.short_ram(frag) if name == "memory" else E.short_disk(frag) if name == "storage" else
                     (a.get("invoiceName") or code))
            items.append({"code": code, "fragment": frag, "label": T("{0}  (+{1}/月)", label, E.fmt_price(mo, sym)),
                          "default": code == fam.get("default")})
        fams[name] = {"mandatory": bool(fam.get("mandatory")), "items": items}
    mo, setup = E.monthly_and_setup(p)
    return {"planCode": plan_code, "name": p["invoiceName"], "monthly": mo, "setup": setup, "currency": sym,
            "dcs": [{"code": d, "label": E.dc_label(d)} for d in E.allowed_dcs(p)],
            "regions": E.allowed_regions(p), "defaults": defaults, "families": fams}
