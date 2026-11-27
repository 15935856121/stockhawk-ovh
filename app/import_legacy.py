"""Import stopped task drafts from the Go ovh-sniper config.json."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

from sqlalchemy import select, text

from .config import MIN_POLL_INTERVAL
from .db import SessionLocal, auto_migrate, engine
from .models import Task, User
from .ovh_engine import SUBSIDIARIES, strip_plan_suffix
from .pricing import vat_for


def task_drafts(config: dict) -> list[dict]:
    interval = float(config.get("monitor", {}).get("check_interval", 5))
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("monitor.check_interval must be a positive number")
    drafts = []
    for account in config["accounts"]:
        if not account.get("enabled", True):
            continue
        endpoint = account.get("endpoint", "ovh-eu")
        subsidiaries = SUBSIDIARIES.get(endpoint)
        if not subsidiaries:
            raise ValueError("unsupported OVH endpoint")
        subsidiary = account.get("ovh_subsidiary", subsidiaries[0]).strip().upper().removeprefix("GO-OVH-")
        if subsidiary not in subsidiaries:
            raise ValueError("OVH subsidiary does not match the endpoint")
        for target in account.get("targets", []):
            plan = target["plan_code"].strip()
            dcs = list(dict.fromkeys(dc.strip().lower() for dc in target.get("datacenters", [])))
            options = list(dict.fromkeys(target.get("options", [])))
            if not re.fullmatch(r"[\w.\-]{2,80}", plan):
                raise ValueError("invalid OVH plan code")
            if len(dcs) > 20 or any(not re.fullmatch(r"[a-z]{2,5}", dc) for dc in dcs):
                raise ValueError(f"invalid datacenter list for {plan}")
            if any(not re.fullmatch(r"[\w.\-]{2,120}", code) for code in options):
                raise ValueError(f"invalid option code for {plan}")

            selected = {"memory": "", "storage": "", "bandwidth": ""}
            extras = []
            for code in options:
                if code.startswith("ram-"):
                    family = "memory"
                elif code.startswith(("softraid-", "hardraid-")):
                    family = "storage"
                elif code.startswith("bandwidth-"):
                    family = "bandwidth"
                else:
                    extras.append(code)
                    continue
                if selected[family]:
                    raise ValueError(f"multiple {family} options for {plan}")
                selected[family] = code if family == "bandwidth" else strip_plan_suffix(code, plan)

            drafts.append(dict(
                name=(target.get("name") or plan)[:100], endpoint=endpoint, subsidiary=subsidiary,
                catalog_type="eco", plan_code=plan, plan_codes=plan, datacenters=",".join(dcs),
                extra_addons=",".join(extras), **selected,
                vat_rate=vat_for(subsidiary), poll_interval=max(MIN_POLL_INTERVAL, interval),
            ))
    return drafts


def import_drafts(username: str, drafts: list[dict]) -> int:
    identity = ("name", "endpoint", "subsidiary", "plan_code", "datacenters",
                "memory", "storage", "bandwidth", "extra_addons")
    auto_migrate()
    with SessionLocal.begin() as db:
        if engine.dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        owner = db.scalar(select(User).where(User.username == username, User.is_admin, User.is_active))
        if owner is None:
            raise ValueError("create the StockHawk owner account before importing tasks")
        created = 0
        for draft in drafts:
            exists = db.scalar(select(Task.id).filter_by(user_id=owner.id, **{k: draft[k] for k in identity}).limit(1))
            if exists is None:
                db.add(Task(user_id=owner.id, **draft, quantity=1, max_orders=1,
                            dry_run=True, auto_pay=False, enabled=False, status="stopped"))
                created += 1
        return created


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", help="path to the Go ovh-sniper config.json, or - for stdin")
    parser.add_argument("--owner", required=True, help="StockHawk owner username")
    args = parser.parse_args()
    try:
        raw = sys.stdin.read() if args.config == "-" else Path(args.config).read_text(encoding="utf-8-sig")
        drafts = task_drafts(json.loads(raw.removeprefix("\ufeff")))
        created = import_drafts(args.owner, drafts)
    except (KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
        parser.exit(1, f"Import failed: {exc}\n")
    print(f"Created {created} stopped task draft(s). Skipped {len(drafts) - created} existing draft(s).")


if __name__ == "__main__":
    main()
