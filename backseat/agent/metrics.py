"""System metrics, Termux battery status, and public status/vitals caches."""

import json
import os
import re
import subprocess
import threading
import time
from typing import Optional

import psutil

from . import config

request_count: int = 0

_status_cache: dict = {"at": 0.0, "data": None}
_vitals_cache: dict = {"at": 0.0, "data": None}
_battery_cache: dict = {"at": 0.0, "data": None}
_vitals_lock = threading.Lock()


def increment_request_count() -> int:
    global request_count
    request_count += 1
    return request_count


def _get_cpu_percent() -> float:
    try:
        return float(psutil.cpu_percent(interval=None))
    except (PermissionError, Exception):
        pass
    # On Android/Termux, /proc/stat is blocked by SELinux for non-root apps.
    # Fallback to parsing top output if available:
    try:
        out = subprocess.check_output(["top", "-n", "1", "-b"], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            if "%cpu" in line and "%idle" in line:
                total_m = re.search(r"(\d+)%cpu", line)
                idle_m = re.search(r"(\d+)%idle", line)
                if total_m and idle_m:
                    total = float(total_m.group(1))
                    idle = float(idle_m.group(1))
                    if total > 0:
                        return round(((total - idle) / total) * 100.0, 1)
    except Exception:
        pass
    try:
        return round(sum(p.info.get("cpu_percent") or 0.0 for p in psutil.process_iter(["cpu_percent"])), 1)
    except Exception:
        return 0.0


def _system_snapshot() -> dict:
    """CPU, RAM, storage and the busiest processes."""
    try:
        ram = psutil.virtual_memory()
    except Exception:
        ram = None

    try:
        disk = psutil.disk_usage(os.path.expanduser("~"))
    except Exception:
        try:
            disk = psutil.disk_usage("/")
        except Exception:
            disk = None

    procs = []
    try:
        for p in sorted(
            psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent"]),
            key=lambda x: (x.info.get("cpu_percent") or 0) if x.info else 0,
            reverse=True,
        )[:10]:
            if not p.info:
                continue
            procs.append({
                "pid": p.info.get("pid", 0),
                "name": p.info.get("name") or "unknown",
                "cpu_percent": round(p.info.get("cpu_percent") or 0, 1),
                "mem_percent": round(p.info.get("memory_percent") or 0, 1),
            })
    except Exception:
        pass

    return {
        "cpu_percent": _get_cpu_percent(),
        "ram_percent": ram.percent if ram else 0.0,
        "ram_used_mb": (ram.used // (1024 * 1024)) if ram else 0,
        "ram_total_mb": (ram.total // (1024 * 1024)) if ram else 0,
        "storage_percent": disk.percent if disk else 0.0,
        "storage_used_gb": round(disk.used / (1024 ** 3), 1) if disk else 0.0,
        "storage_total_gb": round(disk.total / (1024 ** 3), 1) if disk else 0.0,
        "uptime_seconds": int(time.time() - config.START_TIME),
        "processes": procs,
    }


def _battery() -> Optional[dict]:
    """termux-battery-status, at most once every 5 minutes; None if Termux:API isn't installed."""
    now = time.time()
    if now - _battery_cache["at"] < 300:
        return _battery_cache["data"]
    data = None
    try:
        out = subprocess.run(["termux-battery-status"], capture_output=True, text=True, timeout=4).stdout
        b = json.loads(out)
        data = {
            "percent": int(b["percentage"]),
            "charging": b.get("status") in ("CHARGING", "FULL"),
            "temp_c": round(float(b["temperature"]), 1) if b.get("temperature") is not None else None,
        }
    except Exception:
        data = None
    _battery_cache.update(at=now, data=data)
    return data
