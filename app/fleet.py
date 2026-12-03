"""Account-scoped read model for the dedicated-server and VPS fleet."""
import asyncio
from collections import defaultdict
import datetime as dt
from decimal import Decimal
import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import select

from . import account as A
from . import fx as FX
from . import hardware_compare as HW
from . import ovh_engine as E
from . import ovh_views as OV
from . import server_aliases as SA
from . import service_details as SD
from .config import APP_TZ
from .i18n import T, get_lang, lang_scope
from .models import Credential
from .worker import load_creds


def verified_credentials(db, user_id):
    return list(db.scalars(select(Credential).where(
        Credential.user_id == user_id, Credential.verified_at.is_not(None),
        Credential.endpoint.in_(E.ENDPOINTS), Credential.app_key_enc != "",
        Credential.app_secret_enc != "", Credential.consumer_key_enc != "").order_by(Credential.endpoint)))


def months(period):
    match = re.fullmatch(r"P([1-9][0-9]*)([MY])", period or "")
    return int(match[1]) * (12 if match[2] == "Y" else 1) if match else None


def monthly_amount(price, period):
    quoted_months = months(price.get("duration")) or months(period)
    amount = price.get("amount")
    return Decimal(str(amount)) / quoted_months if amount is not None and quoted_months else None


def renewal_due(row):
    price = row.get("price") or {}
    recurring = monthly_amount(price, row.get("period"))
    billing_months = months(row.get("period")) or months(price.get("duration"))
    return recurring * billing_months if recurring is not None and billing_months else None


def cost_ledger(rows, today=None):
    today = today if today is not None else dt.datetime.now(ZoneInfo(APP_TZ)).date()
    horizon = today + dt.timedelta(days=30)
    grouped = defaultdict(Decimal)
    due_totals = defaultdict(Decimal)
    upcoming = []
    unknown = partial = 0
    for row in rows:
        if row.get("cancelling"):
            continue
        price = row.get("price") or {}
        currency = price.get("currency")
        amount = monthly_amount(price, row.get("period"))
        if amount is None or not currency:
            unknown += 1
        else:
            grouped[row["endpoint"], currency] += amount
            partial += int(bool(price.get("partial")))
        if row.get("mode") not in ("automatic", "manual"):
            continue
        try:
            expiration = dt.date.fromisoformat((row.get("expiration") or "")[:10])
        except ValueError:
            continue
        if today <= expiration <= horizon:
            due = renewal_due(row)
            if due is not None and currency:
                due_totals[currency] += due
            upcoming.append({
                "name": row["name"], "alias": row.get("alias") or "", "endpoint": row["endpoint"],
                "expiration": expiration.isoformat(), "mode": row["mode"], "currency": currency,
                "amount": float(due) if due is not None else None, "partial": bool(price.get("partial")),
                "url": row["url"] + "/renewal",
            })
    monthly = []
    cny = Decimal(0)
    unknown_fx = []
    for (endpoint, currency), amount in sorted(grouped.items()):
        rate = FX.rate_nowait(currency).get("rate")
        if rate is None:
            unknown_fx.append(currency)
        else:
            cny += amount * Decimal(str(rate))
        monthly.append({"endpoint": endpoint, "currency": currency, "monthly": float(amount)})
    upcoming.sort(key=lambda row: (row["expiration"], row["name"]))
    return {"monthly": monthly, "monthlyCny": float(cny) if len(unknown_fx) < len(monthly) else None,
            "missingPrice": unknown, "partialPrice": partial, "missingExchange": sorted(set(unknown_fx)),
            "upcoming": upcoming, "upcomingTotals": {key: float(amount) for key, amount in sorted(due_totals.items())}}


def asset(endpoint, kind, row, renewal):
    name = row["name"]
    ips = [address for address in [row.get("ip"), *(row.get("ips") or [])] if address]
    path = "/servers" if kind == "dedicated" else "/vps"
    price = renewal.get("price") or {}
    legacy = (row.get("serviceInfo") or {}).get("renew") or {}
    mode = renewal.get("mode") or {True: "automatic", False: "manual"}.get(legacy.get("automatic"), "")
    period = renewal.get("period") or (f"P{legacy['period']}M" if legacy.get("period") else "")
    amount = monthly_amount(price, period)
    monthly = float(amount) if amount is not None else None
    currency = price.get("currency")
    rate = FX.rate_nowait(currency)["rate"] if monthly is not None and currency else None
    return {"kind": kind, "endpoint": endpoint, "name": name,
            "display": row.get("displayName") or row.get("display") or "",
            "dc": row.get("datacenter") or row.get("zone") or "", "dcLabel": row.get("dcLabel") or "",
            "state": row.get("state") or "", "stateLabel": row.get("stateCn") or "",
            "model": row.get("commercialRange") or row.get("model") or row.get("offer") or "",
            "cpu": row.get("cpu") or "", "ips": ips, "expiration": row.get("expiration"),
            "daysLeft": row.get("daysLeft"), "mode": mode,
            "period": period, "price": price, "monthly": monthly,
            "monthlyCny": monthly * rate if rate is not None else None,
            "monthlyCnyText": FX.cny(monthly, currency) if monthly is not None else "",
            "cancelling": renewal.get("cancelling", legacy.get("deleteAtExpiration") is True),
            "url": f"{path}/{endpoint}/{quote(name, safe='')}"}


class Inventory:
    def __init__(self):
        self.entries = {}
        self.vps_views = {}

    def get(self, credential, creds, dedicated):
        uid, endpoint = credential.user_id, credential.endpoint
        lang = get_lang()
        key = (uid, endpoint, credential.updated_at, lang)
        for old in list(self.entries):
            if old[:2] == key[:2] and old[2] != key[2]:
                self.entries.pop(old)
        entry = self.entries.setdefault(key, {"rows": [], "servers": [], "notices": [], "ts": 0, "task": None, "names": ()})
        names = tuple(row["name"] for row in dedicated.get("rows", []))
        running = bool(entry["task"] and not entry["task"].done())
        if not running and (time.monotonic() - entry["ts"] > A.CACHE_TTL or entry["names"] != names):
            entry["task"] = asyncio.create_task(self._load(entry, endpoint, creds, dedicated, names, lang))
            running = True
        return entry["rows"], entry["servers"], entry["notices"], running

    async def _load(self, entry, endpoint, creds, dedicated, names, lang):
        try:
            rows, servers, notices = await asyncio.to_thread(self._fetch, endpoint, creds, dedicated, lang)
        except Exception:
            rows, servers = entry["rows"], entry["servers"]
            notices = [T("{0} 的资产信息暂时无法读取。", endpoint)]
        entry.update(rows=rows, servers=servers, notices=notices, ts=time.monotonic(), names=names)

    def _fetch(self, endpoint, creds, dedicated, lang):
        client = E.make_client(endpoint, *creds, timeout=(4, 10))
        servers = dedicated.get("rows") or []
        notices = []
        if dedicated.get("total", 0) > len(servers):
            try:
                with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
                    servers = A.fetch_servers(client, pool, limit=None)["rows"]
            except Exception:
                notices.append(T("{0} 的部分独服信息暂时无法读取。", endpoint))
        vps = OV.vps_inventory(client, include_service=True, limit=None)["vps"]
        if vps["error"] or vps["failed"]:
            notices.append(T("{0} 的部分 VPS 信息暂时无法读取。", endpoint))
        services = [(kind, row) for kind, rows in (("dedicated", servers), ("vps", vps["rows"]))
                    for row in rows if not row.get("error")]

        def build(service):
            kind, row = service
            with lang_scope(lang):
                legacy = row.get("serviceInfo") or {}
                renewal = SD.renewal_from_info(client, legacy, include_price=True)
                return asset(endpoint, kind, row, renewal)

        with ThreadPoolExecutor(max_workers=A.WORKERS) as pool:
            return list(pool.map(build, services)), servers, notices

    def remember_vps(self, credential, rows):
        key = (credential.user_id, credential.endpoint)
        self.vps_views[key] = (credential.updated_at,
                               [asset(credential.endpoint, "vps", row, {}) for row in rows if not row.get("error")])

    def cached_assets(self, credential):
        prefix = (credential.user_id, credential.endpoint, credential.updated_at)
        entries = (entry for key, entry in self.entries.items() if key[:3] == prefix)
        combined = max(entries, key=lambda entry: entry["ts"], default={}).get("rows", [])
        seen = {row["name"] for row in combined}
        revision, vps = self.vps_views.get(prefix[:2], (None, []))
        if revision == credential.updated_at:
            combined = combined + [row for row in vps if row["name"] not in seen]
        return combined


inventory = Inventory()


def view(db, user_id):
    rows, notices, loading = [], [], False
    for credential in verified_credentials(db, user_id):
        endpoint = credential.endpoint
        keys = load_creds(user_id, endpoint)
        if not keys:
            notices.append(T("{0} 的资产信息暂时无法读取。", endpoint))
            continue
        entry = A.cache.get(user_id, endpoint, keys)
        loading |= entry["loading"]
        if entry["data"] is None:
            continue
        accounts = entry["data"]
        dedicated = accounts.get("servers") or {}
        raw = dedicated.get("rows") or []
        if (accounts.get("authInvalid") or "servers" in (accounts.get("errors") or {}) or
                any(row.get("error") for row in raw)):
            notices.append(T("{0} 的部分独服信息暂时无法读取。", endpoint))
        assets, full_servers, failures, running = inventory.get(credential, keys, dedicated)
        if not assets and running:
            assets = [asset(endpoint, "dedicated", row, {}) for row in raw if not row.get("error")]
        loading |= running
        notices.extend(failures)
        names = [row["name"] for row in assets]
        aliases = SA.read(db, user_id, endpoint, names)
        summaries = HW.comparison_summaries(db, user_id, endpoint, full_servers or raw, entry["billing"])
        rows.extend({**row, "alias": aliases.get(row["name"], ""), "comparison": summaries.get(row["name"])}
                    for row in assets)
    return {"rows": rows, "notices": notices, "loading": loading, "ledger": cost_ledger(rows)}


def cached_assets(db, user_id):
    """Use only existing inventory snapshots for the global command palette."""
    for credential in verified_credentials(db, user_id):
        endpoint = credential.endpoint
        existing = inventory.cached_assets(credential)
        seen = {row["name"] for row in existing}
        snapshot = A.cache.snapshot(user_id, endpoint)
        servers = ((snapshot.get("data") or {}).get("servers") or {}).get("rows") or []
        rows = existing + [asset(endpoint, "dedicated", row, {})
                           for row in servers if row["name"] not in seen and not row.get("error")]
        aliases = SA.read(db, user_id, endpoint, [row["name"] for row in rows])
        yield from ({**row, "alias": aliases.get(row["name"], "")} for row in rows)
