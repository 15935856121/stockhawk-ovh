"""Shared availability poller.

All tasks (and live-stock page viewers) watching the same (endpoint, planCode) share ONE
poll loop, run at the fastest interval requested by its subscribers and never faster than
MIN_POLL_INTERVAL. So 50 users sniping RISE-1 cost OVH one request per interval.
"""
from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from collections import deque
from email.utils import parsedate_to_datetime

import httpx

from .config import MIN_POLL_INTERVAL
from . import ovh_engine as E
from .i18n import T, tr

log = logging.getLogger("poller")
VIEWER_INTERVAL = max(MIN_POLL_INTERVAL, 10.0)   # live-stock page refresh rate per plan
VIEWER_TTL = 45.0                                # viewer subscription expires without a refresh
MAX_FEEDS = 300                                  # hard cap on concurrent plan feeds


class Feed:
    def __init__(self, hub: "PollHub", endpoint: str, plan: str):
        self.hub, self.endpoint, self.plan = hub, endpoint, plan
        self.subs: dict[int, tuple[float, asyncio.Event]] = {}  # task id -> (interval, wake event)
        self.viewers_until = 0.0
        self.data: list[dict] | None = None
        self.error: str | None = None
        self.version = 0
        self.last_ok = 0.0
        self.last_ms = 0
        self.task: asyncio.Task | None = None
        self.hot_until = 0.0
        self.backoff_sec = 0.0
        self.rate_limited_count = 0
        self.recent_ms: deque[int] = deque(maxlen=60)
        self._last_stock_sig: tuple | None = None
        self._failures = 0

    def alive(self) -> bool:
        return bool(self.subs) or time.time() < self.viewers_until

    def interval(self) -> float:
        cands = [iv for iv, _ in self.subs.values()]
        if time.time() < self.viewers_until:
            cands.append(VIEWER_INTERVAL)
        return max(MIN_POLL_INTERVAL, min(cands) if cands else VIEWER_INTERVAL)

    @property
    def mode(self):
        if self.backoff_sec:
            return "backoff"
        return "hot" if time.time() < self.hot_until else "cruise"

    def effective_interval(self):
        if self.backoff_sec:
            return self.backoff_sec
        if self.mode == "hot":
            return MIN_POLL_INTERVAL
        return max(MIN_POLL_INTERVAL, self.interval() * random.uniform(0.92, 1.08))

    def _backoff(self, retry_after=None):
        self._failures += 1
        try:
            seconds = float(retry_after)
        except (ValueError, TypeError):
            try:
                seconds = parsedate_to_datetime(retry_after).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError, AttributeError):
                seconds = 0
        if not math.isfinite(seconds) or seconds <= 0:
            seconds = max(MIN_POLL_INTERVAL, self.backoff_sec * 2)
        self.backoff_sec = min(60, max(MIN_POLL_INTERVAL, seconds))

    async def poll_once(self, client):
        url = f"{E.ENDPOINTS[self.endpoint]}/dedicated/server/datacenter/availabilities"
        started = time.monotonic()
        self.hub.requests += 1
        self.hub.logical_polls += max(1, len(self.subs))
        try:
            response = await client.get(url, params={"planCode": self.plan})
            if response.status_code == 429:
                self.rate_limited_count += 1
                self.hub.rate_limited_count += 1
                self._backoff(response.headers.get("Retry-After"))
                self.error = T("OVH 限流 429，等待 {0:.0f}s", self.backoff_sec)
            else:
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, list):
                    raise ValueError("Invalid OVH availability response")
                sig = tuple(sorted((entry.get("fqn") or "", dc.get("datacenter") or "", dc.get("availability") or "")
                                   for entry in data for dc in entry.get("datacenters") or []))
                now = time.time()
                if self._last_stock_sig is not None and sig != self._last_stock_sig:
                    self.hot_until = now + 180
                self._last_stock_sig = sig
                self.data, self.error, self.last_ok = data, None, now
                self.backoff_sec, self._failures = 0.0, 0
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
            if self._failures or self.backoff_sec:
                self._backoff()
            else:
                self._failures += 1
            self.error = f"{type(exc).__name__}: {exc}"
        self.last_ms = int((time.monotonic() - started) * 1000)
        self.recent_ms.append(self.last_ms)
        self.version += 1
        for _, wake in list(self.subs.values()):
            wake.set()

    async def run(self):
        client = self.hub.client(self.endpoint)
        try:
            while self.alive():
                started = time.monotonic()
                await self.poll_once(client)
                delay = self.effective_interval()
                await asyncio.sleep(delay if self.backoff_sec else max(0, delay - (time.monotonic() - started)))
        finally:
            if self.hub.feeds.get((self.endpoint, self.plan)) is self:
                self.hub.feeds.pop((self.endpoint, self.plan), None)


class PollHub:
    def __init__(self):
        self.feeds: dict[tuple, Feed] = {}
        self._clients: dict[str, httpx.AsyncClient] = {}
        self.requests = 0
        self.logical_polls = 0
        self.rate_limited_count = 0

    def client(self, endpoint: str) -> httpx.AsyncClient:
        c = self._clients.get(endpoint)
        if c is None:
            c = httpx.AsyncClient(timeout=httpx.Timeout(8, connect=4), headers={"User-Agent": "ovh-sniper-web/1.1"},
                                  limits=httpx.Limits(max_keepalive_connections=20, max_connections=50))
            self._clients[endpoint] = c
        return c

    def _feed(self, endpoint: str, plan: str) -> Feed:
        key = (endpoint, plan)
        feed = self.feeds.get(key)
        if feed is None or (feed.task is not None and feed.task.done()):
            if len(self.feeds) >= MAX_FEEDS:
                raise RuntimeError(T("同时监控的型号过多，请稍后再试"))
            feed = Feed(self, endpoint, plan)
            self.feeds[key] = feed
        return feed

    def _ensure_running(self, feed: Feed) -> None:
        if feed.task is None or feed.task.done():
            feed.task = asyncio.create_task(feed.run(), name=f"feed:{feed.endpoint}:{feed.plan}")

    def subscribe(self, sid: int, endpoint: str, plan: str, interval: float, event: asyncio.Event) -> Feed:
        feed = self._feed(endpoint, plan)
        feed.subs[sid] = (max(MIN_POLL_INTERVAL, interval), event)
        self._ensure_running(feed)
        return feed

    def unsubscribe(self, sid: int, endpoint: str, plan: str) -> None:
        feed = self.feeds.get((endpoint, plan))
        if feed:
            feed.subs.pop(sid, None)

    def watch(self, endpoint: str, plan: str) -> Feed:
        """Viewer subscription for the live-stock page; expires VIEWER_TTL s after the last call."""
        feed = self._feed(endpoint, plan)
        feed.viewers_until = time.time() + VIEWER_TTL
        self._ensure_running(feed)
        return feed

    def stats(self) -> list[dict]:
        out = []
        for f in self.feeds.values():
            in_stock = None
            if f.data is not None and not f.error:
                in_stock = sum(
                    1 for e in f.data for d in (e.get("datacenters") or [])
                    if E.stock_available(d.get("availability"))
                )
            latest = sorted(f.recent_ms)
            out.append({
                "mode": f.mode, "p95_ms": latest[math.ceil(.95 * len(latest)) - 1] if latest else None,
                "rate_limited_count": f.rate_limited_count,
                "endpoint": f.endpoint, "plan": f.plan, "subscribers": len(f.subs),
                "viewers": time.time() < f.viewers_until, "interval": f.interval(),
                "polls": f.version, "last_ms": f.last_ms, "last_ok": f.last_ok or None,
                "in_stock": in_stock, "error": f.error,
            })
        return out

    def savings(self):
        return 100 * (1 - self.requests / self.logical_polls) if self.logical_polls else 0.0

    async def close(self):
        for c in self._clients.values():
            await c.aclose()


hub = PollHub()
_inventory_cache: dict[str, tuple[float, list[dict]]] = {}


async def public_inventory(endpoint: str) -> list[dict]:
    cached = _inventory_cache.get(endpoint)
    if cached and time.monotonic() - cached[0] < 90:
        return cached[1]
    path = f"{E.ENDPOINTS[endpoint]}/dedicated/server/datacenter/availabilities"
    response = await hub.client(endpoint).get(path)
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list):
        raise ValueError("Invalid OVH inventory response")
    _inventory_cache[endpoint] = (time.monotonic(), rows)
    return rows


async def fetch_once(endpoint: str, plan: str) -> list[dict]:
    """One-off availability fetch for the UI; reuses live feed data when fresh."""
    feed = hub.feeds.get((endpoint, plan))
    if feed and feed.data is not None and time.time() - feed.last_ok < max(10, feed.interval() * 2):
        return feed.data
    r = await hub.client(endpoint).get(f"{E.ENDPOINTS[endpoint]}/dedicated/server/datacenter/availabilities",
                                       params={"planCode": plan})
    r.raise_for_status()
    return r.json()
