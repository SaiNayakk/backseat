"""Managed app persistence, process lifecycle, adoption, and watchdog."""

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import psutil

from . import config, guard

# Managed long-running processes ("apps"), keyed by name.
# Persisted fields: name, command, cwd, desired_state ("running"/"stopped"), heavy.
# Runtime-only fields (never written to disk): _proc, pid, status, restart_count,
# started_at, next_restart_at, boot_hold_until, held_reasons.
_apps: dict[str, dict] = {}
_apps_lock = threading.RLock()


# ── Apps: persistence ──────────────────────────────────────────────────────────

def _persist_apps() -> None:
    """Write the subset of app state that should survive a restart."""
    with _apps_lock:
        data = [
            {
                "name": a["name"],
                "command": a["command"],
                "cwd": a.get("cwd"),
                "desired_state": a["desired_state"],
                **({"heavy": True} if a.get("heavy") else {}),
            }
            for a in _apps.values()
        ]
    config.APPS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.APPS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(config.APPS_FILE)


def _load_apps_file() -> list[dict]:
    if not config.APPS_FILE.exists():
        return []
    try:
        return json.loads(config.APPS_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        config.log.warning("Could not read apps.json, starting with no apps.")
        return []


def _new_app_entry(name: str, command: str, cwd: Optional[str], heavy: bool = False) -> dict:
    return {
        "heavy": bool(heavy),
        "boot_hold_until": 0.0,
        "held_reasons": [],
        "name": name,
        "command": command,
        "cwd": cwd,
        "desired_state": "running",
        "_proc": None,
        "pid": None,
        "create_time": None,
        "status": "stopped",
        "restart_count": 0,
        "started_at": None,
        "next_restart_at": 0.0,
    }


# ── Apps: process lifecycle ─────────────────────────────────────────────────────

def _rotate_log_if_needed(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > config.MAX_LOG_BYTES:
            backup = path.with_suffix(path.suffix + ".1")
            if backup.exists():
                backup.unlink()
            path.rename(backup)
    except OSError:
        pass


def _shell_command(app: dict) -> str:
    cwd = app.get("cwd")
    if cwd:
        expanded = str(Path(cwd).expanduser())
        return f"cd {shlex.quote(expanded)} && ( {app['command']} )"
    return app["command"]


def _save_runtime() -> None:
    """Caller must hold _apps_lock."""
    data = {
        a["name"]: {"pid": a.get("pid"), "create_time": a.get("create_time")}
        for a in _apps.values()
        if a.get("pid")
    }
    try:
        config.RUNTIME_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = config.RUNTIME_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(config.RUNTIME_FILE)
    except OSError:
        pass


def _load_runtime() -> dict:
    try:
        return json.loads(config.RUNTIME_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _create_time(pid: int) -> Optional[float]:
    """An identifier for this particular process start, so a reused pid isn't mistaken for it.

    psutil needs /proc/stat for this, which Android denies; the process's own
    /proc/<pid>/stat still has its start time in clock ticks since boot, which
    serves the same purpose (compared only for equality)."""
    try:
        return psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return None
    except Exception:
        pass
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        return float(raw[raw.rindex(")") + 2 :].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _spawn_app(app: dict) -> None:
    """Start (or restart) the process for an app. Caller must hold _apps_lock."""
    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_path = config.LOGS_DIR / f"{app['name']}.log"
    _rotate_log_if_needed(log_path)
    log_fh = open(log_path, "a", buffering=1, encoding="utf-8", errors="replace")

    popen_kwargs = dict(shell=True, stdout=log_fh, stderr=subprocess.STDOUT)
    if sys.platform != "win32":
        popen_kwargs["start_new_session"] = True  # survives the agent process dying

    try:
        proc = subprocess.Popen(_shell_command(app), **popen_kwargs)
    finally:
        log_fh.close()

    app["_proc"] = proc
    app["pid"] = proc.pid
    app["create_time"] = _create_time(proc.pid)
    app["status"] = "running"
    app["started_at"] = time.time()
    _save_runtime()
    config.log.info(f"App '{app['name']}' started (pid {proc.pid})")


def _proc_matches_app(app: dict, cwd: Optional[str], cmdline: str) -> bool:
    """Best-effort match between a live process and a registered app.

    Prefers cwd: apps commonly share a long command prefix (e.g. the same
    PATH export used to fix Termux's minimal SSH PATH), which makes a
    truncated command-substring match ambiguous between them, but their cwd
    is reliably distinct. Falls back to a full-command substring match
    (not truncated — a short prefix has the same ambiguity problem cwd solves)
    for apps with no cwd set.
    """
    app_cwd = app.get("cwd")
    if app_cwd and cwd:
        try:
            if Path(app_cwd).resolve() == Path(cwd).resolve():
                return True
        except OSError:
            pass
        return False
    return bool(app["command"]) and app["command"] in cmdline


def _is_app_alive(app: dict) -> bool:
    """Best-effort liveness check, valid across agent restarts (no _proc handle)."""
    proc = app.get("_proc")
    if proc is not None:
        return proc.poll() is None
    pid = app.get("pid")
    if not pid or not psutil.pid_exists(pid):
        return False
    # Same pid and same start time is the same process, whatever it looks like now: an app
    # that exec()s (e.g. `sh run.sh` becoming proot) changes both its command line and its
    # cwd, and matching those made the agent think T3 was dead after an agent restart and
    # start a second copy every few seconds (2026-12-21).
    known = app.get("create_time")
    if known is not None:
        current = _create_time(pid)
        if current is not None and abs(current - known) < 1:
            return True
    try:
        candidate = psutil.Process(pid)
        cmdline = " ".join(candidate.cmdline())
        try:
            cwd = candidate.cwd()
        except (psutil.AccessDenied, psutil.ZombieProcess):
            cwd = None
        return _proc_matches_app(app, cwd, cmdline)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False


def _stop_app_process(app: dict) -> None:
    """Best-effort stop of the app and everything it started. Caller must hold _apps_lock.

    Apps run as `sh -c "cd … && ( command )"`, so the tracked pid is a wrapper
    shell. Stopping only that shell used to orphan the real program (e.g.
    cloudflared), and the next start ran a second copy beside it.

    Each app is started in its own session, so its process group holds
    everything it started: signal the group (TERM, then KILL after 5 s). Walking
    the process tree instead needs to read other processes' /proc entries, which
    Android refuses: psutil raised AccessDenied, the stop gave up on the whole
    tree, root included, and every restart left the old process running
    (seen with Sprout's Java hosts on 2026-10-05)."""
    pid = app.get("pid")
    if pid and psutil.pid_exists(pid):
        if not _stop_group(pid):
            _stop_tree(pid)
    proc = app.get("_proc")
    if proc is not None:
        try:
            proc.wait(timeout=1)
        except (subprocess.TimeoutExpired, OSError):
            pass
    app["_proc"] = None
    app["pid"] = None
    app["create_time"] = None
    app["status"] = "stopped"
    _save_runtime()


def _stop_group(pid: int) -> bool:
    """Stops the process group the app leads. False if it isn't a group leader (or not POSIX)."""
    if sys.platform == "win32":
        return False
    try:
        if os.getpgid(pid) != pid:
            return False
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return False
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    return True


def _stop_tree(pid: int) -> None:
    """Fallback: the root and whatever of its tree can be seen. Never skips the root."""
    procs = []
    try:
        root = psutil.Process(pid)
        procs = [root]
        procs += root.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    for p in procs:
        try:
            p.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _, alive = psutil.wait_procs(procs, timeout=5)
    for p in alive:
        try:
            p.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass


def _app_public(app: dict) -> dict:
    uptime = (
        int(time.time() - app["started_at"])
        if app.get("started_at") and app["status"] == "running"
        else None
    )
    return {
        "name": app["name"],
        "command": app["command"],
        "cwd": app.get("cwd"),
        "status": app["status"],
        "pid": app.get("pid"),
        "uptime_seconds": uptime,
        "restart_count": app["restart_count"],
        "desired_state": app["desired_state"],
        "heavy": bool(app.get("heavy")),
        "held_reasons": list(app.get("held_reasons") or []),
    }


def _try_start(app: dict) -> list[str]:
    """Start the app unless the memory guard refuses; returns the refusal reasons. Caller holds _apps_lock."""
    reasons = guard.start_refusal(app)
    if reasons:
        if reasons != app.get("held_reasons"):
            config.log.warning(f"App '{app['name']}' held by the memory guard: {'; '.join(reasons)}")
        app["held_reasons"] = reasons
        app["status"] = "held"
        return reasons
    app["held_reasons"] = []
    _spawn_app(app)
    return []


def _load_and_start_apps() -> None:
    """On agent startup: reload persisted apps and re-adopt or (re)start them."""
    with _apps_lock:
        claimed_pids: set[int] = set()
        runtime = _load_runtime()
        for entry in _load_apps_file():
            name = entry.get("name")
            if not name or not config.APP_NAME_RE.match(name):
                continue
            app = _new_app_entry(name, entry["command"], entry.get("cwd"), entry.get("heavy", False))
            app["desired_state"] = entry.get("desired_state", "running")
            _apps[name] = app
            if app["desired_state"] != "running":
                continue
            # Try to find a still-running process from before the restart by
            # scanning for one whose cwd (or, failing that, full command)
            # matches — pids aren't persisted since they aren't stable across
            # a reboot. claimed_pids stops two apps from adopting the same
            # process when several share a long command prefix.
            adopted = False
            # Exact: the pid we started, if it's still the same process.
            known = runtime.get(name) or {}
            kpid, kct = known.get("pid"), known.get("create_time")
            if kpid and kct and kpid not in claimed_pids:
                ct = _create_time(kpid)
                if ct is not None and abs(ct - kct) < 1:
                    app.update(pid=kpid, create_time=kct, status="running", started_at=time.time())
                    claimed_pids.add(kpid)
                    adopted = True
                    config.log.info(f"App '{name}' already running (pid {kpid}), adopted.")
            if not adopted:
                # Fallback (e.g. the first start after upgrading): prefer a process whose
                # command line contains the app's exact command; only then match by
                # folder, and never pick a shell or ssh session that merely sits in it
                # (home is shared by the tunnel and every ssh login). A wrong pick here
                # once made the agent start a second Cloudflare tunnel.
                exact, by_cwd = [], []
                for proc in psutil.process_iter(["pid", "cmdline", "cwd", "name"]):
                    pid = proc.info["pid"]
                    if pid in claimed_pids or pid == os.getpid():
                        continue
                    cmdline = " ".join(proc.info.get("cmdline") or [])
                    if app["command"] and app["command"] in cmdline:
                        exact.append(pid)
                    elif (proc.info.get("name") or "").lower() not in config.SHELL_NAMES and _proc_matches_app(
                        app, proc.info.get("cwd"), cmdline
                    ):
                        by_cwd.append(pid)
                pick = (exact or by_cwd or [None])[0]
                if pick:
                    app.update(pid=pick, create_time=_create_time(pick), status="running", started_at=time.time())
                    claimed_pids.add(pick)
                    adopted = True
                    config.log.info(f"App '{name}' already running (pid {pick}), adopted.")
            if not adopted:
                if app["heavy"]:
                    # Heavy apps don't pile onto a phone that has just booted: the watchdog
                    # starts them after the boot delay, and only if the memory guard allows.
                    app["boot_hold_until"] = time.time() + guard.limits()["boot_delay_seconds"]
                    app["status"] = "waiting"
                    config.log.info(f"App '{name}' is heavy: starting after the boot delay, if memory allows.")
                else:
                    _spawn_app(app)
        _save_runtime()


def _guard_check() -> None:
    """Stop every heavy app and trip the guard when memory runs out. Caller holds _apps_lock."""
    heavy_running = [a for a in _apps.values() if a.get("heavy") and _is_app_alive(a)]
    if not heavy_running:
        guard.read_memory()  # keep the reading fresh for /guard
        return
    reasons = guard.stop_reasons(guard.read_memory())
    if not reasons:
        return
    stopped = []
    for app in heavy_running:
        app["desired_state"] = "stopped"
        _stop_app_process(app)
        stopped.append(app["name"])
    _persist_apps()
    guard.trip(reasons, stopped)


_next_guard_check = 0.0


def _watchdog_loop() -> None:
    while True:
        time.sleep(config.WATCHDOG_INTERVAL)
        _watchdog_tick()


def _watchdog_tick() -> None:
    """One watchdog pass: the memory guard (every check interval), then restarts."""
    global _next_guard_check
    with _apps_lock:
        if time.time() >= _next_guard_check:
            _next_guard_check = time.time() + guard.limits()["check_interval_seconds"]
            _guard_check()
        for app in list(_apps.values()):
            if app["desired_state"] != "running":
                continue
            if _is_app_alive(app):
                if app["status"] != "running":
                    app["status"] = "running"
                if (
                    app.get("started_at")
                    and app["restart_count"] > 0
                    and time.time() - app["started_at"] > config.STABLE_AFTER_SECONDS
                ):
                    app["restart_count"] = 0
                continue

            now = time.time()
            if app.get("heavy") and app["status"] in ("waiting", "held"):
                # Never started (boot delay) or held by the guard: not a crash, no backoff count.
                if now < app.get("boot_hold_until", 0) or now < app.get("next_restart_at", 0):
                    continue
                if _try_start(app):
                    app["next_restart_at"] = now + guard.limits()["check_interval_seconds"]
                continue

            # Process is dead but should be running — restart with backoff.
            app["status"] = "crashed"
            app["pid"] = None
            app["_proc"] = None
            if now < app.get("next_restart_at", 0):
                continue
            app["restart_count"] += 1
            backoff = min(2 ** min(app["restart_count"], 6), config.MAX_BACKOFF_SECONDS)
            # Won't attempt another restart within `backoff` seconds even if
            # this one also dies immediately — caps restart-loop frequency.
            app["next_restart_at"] = now + backoff
            config.log.warning(
                f"App '{app['name']}' is down, restarting "
                f"(attempt {app['restart_count']}, cooldown {backoff}s)"
            )
            if _try_start(app):
                app["next_restart_at"] = now + max(backoff, guard.limits()["check_interval_seconds"])
