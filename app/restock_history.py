"""Record observed availability transitions without delaying checkout."""
import asyncio
import datetime as dt
import json
import logging
import time
from statistics import median
from uuid import uuid4

from sqlalchemy import delete, select

from . import ovh_engine as E
from .db import SessionLocal
from .models import AppSetting, Task
from .stockcard import AV_TEXT

LIMIT = 200
LEVEL_RANK = {"1H-high": 5, "1H-low": 4, "24H": 3, "72H": 2, "240H": 1}
log = logging.getLogger("restock")


def key(task_id):
    return f"restock_history:{task_id}"


def _read(row):
    try:
        history = json.loads(row.value) if row else []
        return history if isinstance(history, list) else []
    except (TypeError, ValueError):
        return []


def read(db, task_id):
    records = _read(db.get(AppSetting, key(task_id)))
    return [{**item, "datacenter": E.dc_label(item["dc"]),
             "ram": E.short_ram(item["memory"]), "disk": E.short_disk(item["storage"]),
             "status": AV_TEXT.get(item["availability"], item["availability"]),
             "peak_status": AV_TEXT.get(item.get("peak"), item.get("peak"))} for item in reversed(records)]


def latest_times(db, task_ids):
    ids_by_key = {key(task_id): task_id for task_id in task_ids}
    latest = {}
    for row in db.scalars(select(AppSetting).where(AppSetting.key.in_(ids_by_key))):
        records = _read(row)
        if records:
            latest[ids_by_key[row.key]] = records[-1]["time"]
    return latest


def delete_histories(db, task_ids):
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
    tasks = db.scalars(select(Task.id).where(Task.user_id == user_id, Task.endpoint == endpoint))
    keys = [key(task_id) for task_id in tasks]
    return [item for row in db.scalars(select(AppSetting).where(AppSetting.key.in_(keys)))
            for item in _read(row) if item["plan"] == plan_code]


def _save(task_id, changes):
    with SessionLocal.begin() as db:
        if not db.get(Task, task_id):
            return
        setting = db.get(AppSetting, key(task_id))
        history = _read(setting)
        indices = {item["id"]: index for index, item in enumerate(history) if "id" in item}
        for change in changes:
            ident = change.get("id")
            if ident in indices:
                history[indices[ident]] = change
            else:
                if ident:
                    indices[ident] = len(history)
                history.append(change)
        history.sort(key=lambda item: item["time"])
        value = json.dumps(history[-LIMIT:], ensure_ascii=False, separators=(",", ":"))
        if setting:
            setting.value = value
        else:
            db.add(AppSetting(key=key(task_id), value=value))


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
