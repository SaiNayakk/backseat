"""Memory guard for "heavy" apps: refuse to start them without headroom, stop them when memory runs out.

On 2026-12-20 the agent started a heavy app (a stack of JVMs and a database) on a phone that had been
up for 73 days with little memory to spare. The phone thrashed its swap, the display died and it had to
be force-restarted, twice. Light apps never caused trouble, so the guard only governs apps marked
`"heavy": true` in apps.json:

- a heavy app starts (API start/restart, boot, crash restart) only while available memory and swap are
  within the start limits, and never while the guard is tripped;
- at boot, heavy apps wait `boot_delay_seconds` before their first start, so they don't pile onto a
  phone that is still settling;
- every `check_interval_seconds` the guard reads memory; past the stop limits it stops every heavy app,
  marks them stopped, and trips. Nothing heavy starts again until someone clears it (POST /guard/clear).

Load average is deliberately not used: on MediaTek phones a dozen kernel threads sit permanently in
uninterruptible sleep, so the load reads 10-13 on an idle phone.

Limits live in ~/.backseat/agent/guard.json (any subset of DEFAULTS); missing file = defaults.
"""

import json
import threading
import time
from pathlib import Path
from typing import Optional

from . import config

DEFAULTS = {
    "start_min_available_mb": 2500,
    "start_max_swap_percent": 50,
    "stop_below_available_mb": 1200,
    "stop_above_swap_percent": 75,
    "boot_delay_seconds": 120,
    "check_interval_seconds": 30,
}

MEMINFO = Path("/proc/meminfo")
_lock = threading.Lock()
_last_reading: dict = {}


def guard_file() -> Path:
    return config.AGENT_HOME / "guard.json"


def trip_file() -> Path:
    return config.AGENT_HOME / "guard_tripped.json"


def limits() -> dict:
    merged = dict(DEFAULTS)
    try:
        user = json.loads(guard_file().read_text(encoding="utf-8"))
        if isinstance(user, dict):
            merged.update({k: v for k, v in user.items() if k in DEFAULTS and isinstance(v, (int, float))})
    except (OSError, ValueError):
        pass
    return merged


def read_memory() -> Optional[dict]:
    """Available memory (MB) and swap use (%) from /proc/meminfo, which Termux may read.

    Falls back to psutil elsewhere. None if neither works, and then the guard neither blocks nor trips."""
    try:
        values = {}
        for line in MEMINFO.read_text().splitlines():
            key, _, rest = line.partition(":")
            if key in ("MemAvailable", "SwapTotal", "SwapFree"):
                values[key] = int(rest.split()[0])  # kB
        avail = values["MemAvailable"] // 1024
        total, free = values.get("SwapTotal", 0), values.get("SwapFree", 0)
    except (OSError, KeyError, ValueError, IndexError):
        try:
            import psutil

            avail = psutil.virtual_memory().available // (1024 * 1024)
            sw = psutil.swap_memory()
            total, free = sw.total, sw.free
        except Exception:
            return None
    swap_pct = round((total - free) * 100 / total) if total else 0
    reading = {"available_mb": int(avail), "swap_percent": int(swap_pct), "at": time.time()}
    with _lock:
        _last_reading.clear()
        _last_reading.update(reading)
    return reading


def tripped() -> Optional[dict]:
    try:
        return json.loads(trip_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def clear() -> bool:
    try:
        trip_file().unlink()
        config.log.info("Memory guard cleared.")
        return True
    except FileNotFoundError:
        return False


def is_heavy(app: dict) -> bool:
    return bool(app.get("heavy"))


def start_refusal(app: dict) -> list[str]:
    """Why a heavy app may not start now; empty when it may (always empty for light apps)."""
    if not is_heavy(app):
        return []
    trip = tripped()
    if trip:
        return [f"memory guard is tripped since {trip.get('at_iso', '?')} ({'; '.join(trip.get('reasons', []))}); "
                "clear it with POST /guard/clear"]
    reading = read_memory()
    if reading is None:
        return []
    lim = limits()
    reasons = []
    if reading["available_mb"] < lim["start_min_available_mb"]:
        reasons.append(f"available memory {reading['available_mb']} MB < {lim['start_min_available_mb']} MB")
    if reading["swap_percent"] > lim["start_max_swap_percent"]:
        reasons.append(f"swap {reading['swap_percent']}% > {lim['start_max_swap_percent']}%")
    return reasons


def stop_reasons(reading: Optional[dict]) -> list[str]:
    if reading is None:
        return []
    lim = limits()
    reasons = []
    if reading["available_mb"] < lim["stop_below_available_mb"]:
        reasons.append(f"available memory {reading['available_mb']} MB < {lim['stop_below_available_mb']} MB")
    if reading["swap_percent"] > lim["stop_above_swap_percent"]:
        reasons.append(f"swap {reading['swap_percent']}% > {lim['stop_above_swap_percent']}%")
    return reasons


def trip(reasons: list[str], stopped: list[str]) -> None:
    data = {
        "at": time.time(),
        "at_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "reasons": reasons,
        "stopped": stopped,
    }
    try:
        trip_file().parent.mkdir(parents=True, exist_ok=True)
        tmp = trip_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(trip_file())
    except OSError:
        pass
    config.log.warning(f"Memory guard TRIPPED ({'; '.join(reasons)}): stopped {', '.join(stopped) or 'nothing'}")


def status() -> dict:
    return {"limits": limits(), "reading": read_memory(), "tripped": tripped()}
