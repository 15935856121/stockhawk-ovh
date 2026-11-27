#!/usr/bin/env python3
"""Read-only Linux hardware collector for a StockHawk dedicated-server report."""
import datetime as dt
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path


def read_command(*args):
    return subprocess.check_output(args, text=True, env={**os.environ, "LC_ALL": "C"})


def installed_memory():
    try:
        table = Path("/sys/firmware/dmi/tables/DMI").read_bytes()
    except OSError:
        return None

    installed = cursor = 0
    while cursor + 4 <= len(table):
        kind, size = table[cursor:cursor + 2]
        if size < 4 or cursor + size > len(table):
            return None
        data = table[cursor:cursor + size]
        if kind == 17 and size >= 14:
            units = struct.unpack_from("<H", data, 12)[0]
            if units == 0xFFFF:
                return None
            if units == 0x7FFF and size >= 32:
                installed += (struct.unpack_from("<I", data, 28)[0] & 0x7FFFFFFF) * 2**20
            elif units & 0x8000:
                installed += (units & 0x7FFF) * 2**10
            else:
                installed += units * 2**20
        if kind == 127:
            break
        end = table.find(b"\x00\x00", cursor + size)
        if end == -1:
            return None
        cursor = end + 2
    return installed or None


def cpu_sample():
    fields = {k.strip(): v.strip() for k, v in (line.split(":", 1) for line in read_command("lscpu").splitlines() if ":" in line)}
    if not fields.get("Model name"):
        return None
    sockets, cores = (fields.get(key, "") for key in ("Socket(s)", "Core(s) per socket"))
    total_cores = int(sockets) * int(cores) if sockets.isdecimal() and cores.isdecimal() else None
    threads = fields.get("CPU(s)", "")
    return {"model": fields["Model name"], "cores": total_cores or None,
            "threads": int(threads) if threads.isdecimal() and int(threads) else None}


def disk_samples():
    rows = json.loads(read_command("lsblk", "-J", "-b", "-d", "-o", "NAME,TYPE,SIZE,ROTA,TRAN,MODEL"))["blockdevices"]
    result = []
    for row in rows:
        if row["type"] != "disk" or not row["size"] or row["name"].startswith(("nbd", "ram", "zram")):
            continue
        model = (row["model"] or "").upper()
        if any(marker in model for marker in ("LOGICAL", "VOLUME", "ARRAY", "RAID", "PERC")):
            return []
        if row["tran"] == "nvme" or row["name"].startswith("nvme"):
            kind = "nvme"
        elif row["rota"] in (True, False):
            kind = "hdd" if row["rota"] else "ssd"
        else:
            return []
        result.append({"kind": kind, "bytes": row["size"]})
    return result


def link_speed():
    for family in ("-4", "-6"):
        routes = json.loads(read_command("ip", "-j", family, "route", "show", "default"))
        for route in routes:
            try:
                rate = int(Path("/sys/class/net", route["dev"], "speed").read_text())
                return rate if rate > 0 else None
            except (OSError, KeyError, ValueError):
                continue
    return None


def main():
    detector = shutil.which("systemd-detect-virt")
    if detector and subprocess.run([detector, "--quiet"]).returncode == 0:
        sys.exit("Run this collector on the dedicated server's host OS.")
    interfaces = json.loads(read_command("ip", "-j", "addr", "show", "scope", "global"))
    addresses = sorted({addr["local"] for nic in interfaces for addr in nic.get("addr_info", []) if addr.get("local")})
    if not addresses:
        sys.exit("No server IP addresses were found.")
    print(json.dumps({"captured_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                      "addresses": addresses, "cpu": cpu_sample(), "ram_bytes": installed_memory(),
                      "disks": disk_samples(), "link_mbps": link_speed()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
