"""Persist the task's catalog exceptions without changing its purchase rules."""
import json

from sqlalchemy import delete

from .models import AppSetting, task_plans


def key(task_id):
    return f"retired_plans:{task_id}"


def read(db, task_id):
    row = db.get(AppSetting, key(task_id))
    if row is None:
        return []
    try:
        data = json.loads(row.value)
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def update(db, task_id, records):
    row = db.get(AppSetting, key(task_id))
    if not records:
        if row:
            db.delete(row)
        return
    value = json.dumps(records, ensure_ascii=False)
    if row:
        row.value = value
    else:
        db.add(AppSetting(key=key(task_id), value=value))


def delete_tasks(db, task_ids):
    db.execute(delete(AppSetting).where(AppSetting.key.in_([key(task_id) for task_id in task_ids])))


def lifecycle(task, records):
    """Keep the stored error contract while exposing fully retired tasks."""
    selected = {item["planCode"] for item in task_plans(task)}
    retired = {record["planCode"] for record in records}
    return "retired" if task.status == "error" and selected and selected <= retired else task.status
