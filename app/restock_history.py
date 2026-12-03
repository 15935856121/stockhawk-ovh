"""Record observed availability transitions without delaying checkout."""
import asyncio
import datetime as dt
import json
import logging
import math
import time
from statistics import median
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert

from . import ovh_engine as E
from .db import SessionLocal
from .models import AppSetting, RestockEpisode, Task
from .stockcard import AV_TEXT

LIMIT = 200
LEVEL_RANK = {"1H-high": 5, "1H-low": 4, "24H": 3, "72H": 2, "240H": 1}
log = logging.getLogger("restock")


def key(task_id):
    return f"restock_history:{task_id}"


def _values(task_id, item, ident):
    opened = float(item["time"])
    closed = float(item["closed_at"]) if item.get("closed_at") is not None else None
    duration = item.get("duration_sec")
    strings = (ident, item["plan"], item["model"], item["memory"], item["storage"], item["dc"],
               item["availability"], item.get("peak") or item["availability"], item.get("closed_reason", ""))
    if (not all(isinstance(value, str) for value in strings) or not math.isfinite(opened)
            or closed is not None and not math.isfinite(closed)
            or duration is not None and (type(duration) is not int or duration < 1)):
        raise ValueError("Invalid restock episode")
    return {"id": ident, "task_id": task_id, "plan_code": item["plan"], "model_label": item["model"],
            "memory": item["memory"], "storage": item["storage"], "dc": item["dc"],
            "availability": item["availability"], "peak_level": item.get("peak") or item["availability"],
            "opened_at": opened, "closed_at": closed,
            "duration_sec": duration, "closed_reason": item.get("closed_reason", "")}


def _record(row):
    return {"id": row.id, "time": row.opened_at, "plan": row.plan_code, "model": row.model_label,
            "memory": row.memory, "storage": row.storage, "dc": row.dc, "availability": row.availability,
            "peak": row.peak_level, "closed_at": row.closed_at, "duration_sec": row.duration_sec,
            "closed_reason": row.closed_reason}


def migrate_legacy(db):
    entries = list(db.scalars(select(AppSetting).where(AppSetting.key.startswith("restock_history:"))))
    for entry in entries:
        try:
            task_id = int(entry.key.split(":", 1)[1])
            history = json.loads(entry.value)
            if not isinstance(history, list) or not db.get(Task, task_id):
                continue
            rows = []
            for i, item in enumerate(history):
                if "id" not in item and item.get("closed_at") is None:
                    item = {**item, "closed_reason": "legacy"}
                rows.append(_values(task_id, item, item.get("id") or f"legacy:{i}"))
        except (ValueError, KeyError, TypeError, AttributeError):
            log.warning("Could not migrate legacy restock history %s", entry.key)
            continue
        if rows:
            statement = insert(RestockEpisode).on_conflict_do_nothing(index_elements=["id", "task_id"])
            db.execute(statement, rows)
        db.delete(entry)


def read(db, task_id):
    entries = db.scalars(select(RestockEpisode).where(RestockEpisode.task_id == task_id)
                         .order_by(RestockEpisode.opened_at.desc(), RestockEpisode.id.desc()).limit(LIMIT))
    return [{**_record(row), "datacenter": E.dc_label(row.dc), "ram": E.short_ram(row.memory),
             "disk": E.short_disk(row.storage), "status": AV_TEXT.get(row.availability, row.availability),
             "peak_status": AV_TEXT.get(row.peak_level, row.peak_level)} for row in entries]


def latest_times(db, task_ids):
    return dict(db.execute(select(RestockEpisode.task_id, func.max(RestockEpisode.opened_at))
                           .where(RestockEpisode.task_id.in_(task_ids)).group_by(RestockEpisode.task_id)).all())


def delete_histories(db, task_ids):
    db.execute(delete(RestockEpisode).where(RestockEpisode.task_id.in_(task_ids)))
    db.execute(delete(AppSetting).where(AppSetting.key.in_([key(task_id) for task_id in task_ids])))


def summarize(records, tz):
    """Frequency and observed sell-out duration over the last seven days."""
    cutoff = time.time() - 7 * 86400
    hourly = [0] * 24
    durations = []
    for item in records:
        if item["time"] < cutoff:
            continue
        hourly[dt.datetime.fromtimestamp(item["time"], tz).hour] += 1
        if item.get("duration_sec") is not None and not item.get("closed_reason"):
            durations.append(item["duration_sec"])
    return {"count": sum(hourly), "hourly": hourly, "median_sec": median(durations) if durations else None,
            "min_sec": min(durations) if durations else None}


def plan_history(db, user_id, endpoint, plan_code):
    return [_record(row) for row in db.scalars(select(RestockEpisode).join(Task)
            .where(Task.user_id == user_id, Task.endpoint == endpoint, RestockEpisode.plan_code == plan_code,
                   RestockEpisode.opened_at >= time.time() - 7 * 86400))]


def task_statistics(db, task_id, tz):
    rows = db.scalars(select(RestockEpisode).where(RestockEpisode.task_id == task_id,
                                                 RestockEpisode.opened_at >= time.time() - 7 * 86400))
    return summarize((_record(row) for row in rows), tz)


def _save(task_id, changes):
    with SessionLocal.begin() as db:
        if not db.get(Task, task_id):
            return
        statement = insert(RestockEpisode)
        statement = statement.on_conflict_do_update(index_elements=["id", "task_id"], set_={
            "peak_level": statement.excluded.peak_level, "closed_at": statement.excluded.closed_at,
            "duration_sec": statement.excluded.duration_sec, "closed_reason": statement.excluded.closed_reason,
        })
        db.execute(statement, [_values(task_id, item, item.get("id") or uuid4().hex) for item in changes])


class Recorder:
    def __init__(self, task_id):
        self.task_id = task_id
        self.previous = {}
        self.open_episodes: dict[tuple, dict] = {}
        self.pending = []
        self.writer = None

    def observe(self, plan, any_config, data, now):
        if plan["blocked"]:
            return
        code = plan["planCode"]
        observations = {}
        scoped = set(plan["dcs"])
        for row in E.live_stock(code, plan["obj"], data, include_unavailable=True):
            # Match the same catalog and task filters used by checkout. A row can carry sold-out DCs here.
            if not E.pick_stock([row], plan["dcs"], any_config, plan["memory"], plan["storage"]):
                continue
            for dc, status in row["datacenters"]:
                if not scoped or dc in scoped:
                    slot = (code, row["memory"], row["storage"], dc)
                    if slot not in observations or E.stock_available(status):
                        observations[slot] = status
        for slot, status in observations.items():
            available = E.stock_available(status)
            episode = self.open_episodes.get(slot)
            if episode is not None:
                if status == "unavailable":
                    del self.open_episodes[slot]
                    episode.update(closed_at=now, duration_sec=max(1, round(now - episode["time"])))
                    self.pending.append(episode.copy())
                elif available and LEVEL_RANK.get(status, 0) > LEVEL_RANK.get(episode["peak"], 0):
                    episode["peak"] = status
                    self.pending.append(episode.copy())
            elif self.previous.get(slot) == "unavailable" and available:
                plan_code, memory, storage, dc = slot
                episode = {"id": uuid4().hex, "time": now, "closed_at": None, "duration_sec": None,
                           "plan": plan_code, "model": plan["label"], "memory": memory, "storage": storage,
                           "dc": dc, "availability": status, "peak": status}
                self.open_episodes[slot] = episode
                self.pending.append(episode.copy())
            self.previous[slot] = status
        if self.pending and (self.writer is None or self.writer.done()):
            self.writer = asyncio.create_task(self._write())

    async def _write(self):
        while self.pending:
            changes, self.pending = self.pending, []
            try:
                await asyncio.to_thread(_save, self.task_id, changes)
            except Exception:
                log.exception("Could not store restock history for task %s", self.task_id)
                self.pending[:0] = changes
                return

    async def flush(self):
        for episode in self.open_episodes.values():
            self.pending.append({**episode, "closed_at": time.time(), "closed_reason": "stopped"})
        self.open_episodes.clear()
        if self.writer is not None:
            await self.writer
        if self.pending:
            await self._write()
        self.previous.clear()
