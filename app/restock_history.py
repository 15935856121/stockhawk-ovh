"""Record observed availability transitions without delaying checkout."""
import asyncio
import json
import logging

from sqlalchemy import delete, select

from . import ovh_engine as E
from .db import SessionLocal
from .models import AppSetting, Task
from .stockcard import AV_TEXT

LIMIT = 200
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
             "status": AV_TEXT.get(item["availability"], item["availability"])} for item in reversed(records)]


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


def _save(task_id, changes):
    with SessionLocal.begin() as db:
        if not db.get(Task, task_id):
            return
        setting = db.get(AppSetting, key(task_id))
        value = json.dumps((_read(setting) + changes)[-LIMIT:], ensure_ascii=False, separators=(",", ":"))
        if setting:
            setting.value = value
        else:
            db.add(AppSetting(key=key(task_id), value=value))


class Recorder:
    def __init__(self, task_id):
        self.task_id = task_id
        self.previous = {}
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
            if self.previous.get(slot) == "unavailable" and E.stock_available(status):
                plan_code, memory, storage, dc = slot
                self.pending.append({"time": now, "plan": plan_code, "model": plan["label"], "memory": memory,
                                     "storage": storage, "dc": dc, "availability": status})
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
        if self.writer is not None:
            await self.writer
        if self.pending:
            await self._write()
        self.previous.clear()
