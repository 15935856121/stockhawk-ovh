"""The portable task format. Imported tasks never enable a runner."""
import datetime as dt
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .models import Task

SCHEMA = "stockhawk.tasks.v1"
MAX_BYTES = 256 * 1024
PlanCode = Annotated[str, Field(pattern=r"^[a-zA-Z0-9._-]{2,80}$")]
Datacenter = Annotated[str, Field(pattern=r"^[a-z]{2,5}$")]
Catalog = Literal["eco", "baremetalServers"]
Cap = Annotated[float, Field(gt=0)]


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    planCode: PlanCode
    type: Catalog
    label: Annotated[str, Field(max_length=120)] = ""
    memory: Annotated[str, Field(max_length=120)] = ""
    storage: Annotated[str, Field(max_length=160)] = ""
    bandwidth: Annotated[str, Field(max_length=120)] = ""
    dcs: Annotated[list[Datacenter], Field(max_length=20)] = Field(default_factory=list)
    priceCap: Cap | None = None
    waitForListing: bool = False


class Definition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    name: Annotated[str, Field(max_length=100)] = ""
    endpoint: str
    subsidiary: Annotated[str, Field(pattern=r"^[A-Z]{2,6}$")] = "IE"
    catalog_type: Catalog
    pay_mode: Literal["dry", "notify", "order", "pay"]
    poll_interval: Annotated[float, Field(gt=0)] = 10
    max_orders: Annotated[int, Field(ge=1, le=50)] = 1
    price_cap: Cap | None = None
    vat_rate: Annotated[float, Field(ge=1, le=2)] = 1.23
    any_config: bool = False
    prebuild: bool = False
    alert_cooldown: Annotated[int, Field(ge=0, le=1440)] = 10
    os_code: Annotated[str, Field(pattern=r"^[a-zA-Z0-9._-]{1,64}$")] = "none_64.en"
    duration: Literal["P1M", "P3M", "P6M", "P12M", "P24M"] = "P1M"
    pricing_mode: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,32}$")] = "default"
    quantity: Annotated[int, Field(ge=1, le=10)] = 1
    datacenters: Annotated[str, Field(max_length=200, pattern=r"^(?:[a-z]{2,5}(?:,[a-z]{2,5})*)?$")] = ""
    items: Annotated[list[Item], Field(min_length=1, max_length=20)]


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_: Literal["stockhawk.tasks.v1"] = Field(alias="schema")
    exported_at: dt.datetime | None = None
    tasks: Annotated[list[Definition], Field(max_length=50)]


def set_items(task: Task, items: list[dict]) -> None:
    """Update all stored views of a task's ordered configuration selections."""
    first = items[0]
    task.catalog_type, task.plan_code = first["type"], first["planCode"]
    task.plan_codes = ",".join(dict.fromkeys(item["planCode"] for item in items))
    legacy = {}
    for item in items:
        legacy.setdefault(item["planCode"], {key: value for key, value in item.items() if key not in ("planCode", "dcs")})
    task.plan_configs = json.dumps(legacy, ensure_ascii=False)
    task.plan_items = json.dumps(items, ensure_ascii=False)
    task.plan_label = " / ".join(item["label"] or item["planCode"] for item in items)[:200]
    task.memory, task.storage, task.bandwidth = first["memory"], first["storage"], first["bandwidth"]
    task.datacenters = "" if any(not item["dcs"] for item in items) else ",".join(
        dict.fromkeys(dc for item in items for dc in item["dcs"]))[:200]


def export_task(task, items):
    fields = {key: getattr(task, key) for key in Definition.model_fields if key != "items"}
    portable_items = [{**{key: item[key] for key in Item.model_fields if key in item},
                       "priceCap": item.get("priceCap"), "waitForListing": bool(item.get("waitForListing"))} for item in items]
    return {**fields, "items": portable_items}


def restore(definition: Definition, user_id: int, min_interval: float) -> Task:
    data = definition.model_dump(exclude={"items", "pay_mode"})
    pm = definition.pay_mode
    data.update(user_id=user_id, dry_run=pm in ("dry", "notify"), notify_only=pm == "notify", auto_pay=pm == "pay",
                enabled=False, status="stopped", prebuild=data["prebuild"] and pm in ("order", "pay"),
                poll_interval=max(min_interval, data["poll_interval"]))
    task = Task(**data)
    set_items(task, [item.model_dump(exclude_none=True, exclude_defaults=False) for item in definition.items])
    return task
