"""Flask HTTP route handlers for backseat-agent."""

import os
import subprocess
import time
from datetime import datetime, timezone

from flask import Flask, Response, jsonify, redirect, request, stream_with_context

from . import auth, config, dashboard as dashboard_mod, guard, metrics, supervisor, tunnel


def root():
    return redirect("/dashboard", code=302)


def ping():
    """Unauthenticated — used by laptop to check if agent is reachable before pairing."""
    return jsonify({"status": "ok", "paired": auth.paired})


def pair():
    body = request.get_json(silent=True) or {}
    pairing_token = body.get("pairing_token", "")
    ssh_user = body.get("ssh_user", "")
    return auth.pair_client(pairing_token, ssh_user)


def health():
    err = auth.require_auth()
    if err:
        return err
    req_count = metrics.increment_request_count()
    return jsonify(
        {
            **metrics._system_snapshot(),
            "request_count": req_count,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )


def public_status():
    """
    What the public dashboard shows: system load, app names and states, the
    tunnel's public hostnames. Never commands, paths, pids, ports, logs or the
    remote-access address. Cached for a few seconds.
    """
    with metrics._vitals_lock:
        if time.time() - metrics._status_cache["at"] > 5 or metrics._status_cache["data"] is None:
            snap = metrics._system_snapshot()
            snap["processes"] = [{k: p[k] for k in ("name", "cpu_percent", "mem_percent")} for p in snap["processes"][:8]]
            with supervisor._apps_lock:
                apps = [
                    {
                        "name": a["name"],
                        "status": a["status"],
                        "restart_count": a["restart_count"],
                        "uptime_seconds": (
                            int(time.time() - a["started_at"])
                            if a.get("started_at") and a["status"] == "running"
                            else None
                        ),
                    }
                    for a in supervisor._apps.values()
                ]
            routes = tunnel._find_named_tunnel() or []
            snap.update(
                apps=apps,
                battery=metrics._battery(),
                request_count=metrics.request_count,
                tunnel={
                    "active": bool(routes),
                    "hostnames": [{"hostname": r.get("hostname"), "live": bool(r.get("live"))} for r in routes],
                },
            )
            metrics._status_cache.update(at=time.time(), data=snap)
        data = metrics._status_cache["data"]
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _public_cors(resp):
    """CORS for the read-only /public/* endpoints, including preflights.

    Safari/WebKit adds headers to fetches made with `cache: "no-cache"`, which
    turns them into a preflighted request; Flask answers the OPTIONS itself, so
    without this the preflight has no Access-Control-Allow-Origin and the browser
    blocks the real request."""
    if not request.path.startswith("/public/"):
        return resp
    origin = request.headers.get("Origin", "")
    if origin in config.VITALS_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers.add("Vary", "Origin")
        if request.method == "OPTIONS":
            resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
            asked = request.headers.get("Access-Control-Request-Headers", "")
            allowed = [
                h.strip()
                for h in asked.split(",")
                if h.strip().lower() in ("cache-control", "pragma", "content-type")
            ]
            if allowed:
                resp.headers["Access-Control-Allow-Headers"] = ", ".join(allowed)
            resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


def public_vitals():
    with metrics._vitals_lock:
        if time.time() - metrics._vitals_cache["at"] > 30 or metrics._vitals_cache["data"] is None:
            with supervisor._apps_lock:
                states = [a.get("status") for a in supervisor._apps.values()]
            metrics._vitals_cache.update(
                at=time.time(),
                data={
                    "apps_up": sum(1 for st in states if st == "running"),
                    "apps_total": len(states),
                    "cpu_percent": round(metrics._get_cpu_percent()),
                    "server_uptime_seconds": int(time.time() - config.START_TIME),
                    "battery": metrics._battery(),
                },
            )
        data = metrics._vitals_cache["data"]
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "public, max-age=30"
    return resp


def run_command():
    err = auth.require_auth()
    if err:
        return err
    metrics.increment_request_count()

    body = request.get_json(silent=True) or {}
    command = body.get("command", "")
    if not command:
        return jsonify({"detail": "command is required"}), 400

    config.log.info(f"Running command: {command!r}")
    try:
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return jsonify({"detail": "Command timed out after 60 seconds."}), 408

    return jsonify(
        {
            "stdout": result.stdout,
            "stderr": result.stderr,
            "returncode": result.returncode,
        }
    )


# ── Apps ───────────────────────────────────────────────────────────────────────

def apps_list():
    err = auth.require_auth()
    if err:
        return err
    with supervisor._apps_lock:
        return jsonify([supervisor._app_public(a) for a in supervisor._apps.values()])


def apps_create():
    err = auth.require_auth()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    command = (body.get("command") or "").strip()
    cwd = body.get("cwd")
    heavy = bool(body.get("heavy", False))

    if not config.APP_NAME_RE.match(name):
        return jsonify({"detail": "name must be 1-64 chars: letters, digits, '-', '_'"}), 400
    if not command:
        return jsonify({"detail": "command is required"}), 400

    with supervisor._apps_lock:
        if name in supervisor._apps:
            return jsonify(
                {"detail": f"App '{name}' already exists. Remove it first or use /apps/{name}/restart."}
            ), 409
        app_entry = supervisor._new_app_entry(name, command, cwd, heavy)
        reasons = guard.start_refusal(app_entry)
        if reasons:
            return _guard_refusal(name, reasons)
        supervisor._apps[name] = app_entry
        supervisor._spawn_app(app_entry)
        supervisor._persist_apps()
        result = supervisor._app_public(app_entry)

    config.log.info(f"App '{name}' created: {command!r}")
    return jsonify(result), 201


def apps_start(name: str):
    err = auth.require_auth()
    if err:
        return err
    with supervisor._apps_lock:
        app_entry = supervisor._apps.get(name)
        if not app_entry:
            return jsonify({"detail": f"No app named '{name}'."}), 404
        alive = supervisor._is_app_alive(app_entry)
        if not alive:
            reasons = guard.start_refusal(app_entry)
            if reasons:
                return _guard_refusal(name, reasons)
        app_entry["desired_state"] = "running"
        app_entry["restart_count"] = 0
        app_entry["next_restart_at"] = 0.0
        app_entry["boot_hold_until"] = 0.0
        app_entry["held_reasons"] = []
        if not alive:
            supervisor._spawn_app(app_entry)
        supervisor._persist_apps()
        return jsonify(supervisor._app_public(app_entry))


def apps_stop(name: str):
    err = auth.require_auth()
    if err:
        return err
    with supervisor._apps_lock:
        app_entry = supervisor._apps.get(name)
        if not app_entry:
            return jsonify({"detail": f"No app named '{name}'."}), 404
        app_entry["desired_state"] = "stopped"
        supervisor._stop_app_process(app_entry)
        supervisor._persist_apps()
        return jsonify(supervisor._app_public(app_entry))


def apps_restart(name: str):
    err = auth.require_auth()
    if err:
        return err
    with supervisor._apps_lock:
        app_entry = supervisor._apps.get(name)
        if not app_entry:
            return jsonify({"detail": f"No app named '{name}'."}), 404
        # Checked before stopping: a refused restart leaves the running copy alone. While a heavy
        # app runs, its own memory counts against it, so only the trip state is checked here.
        if guard.is_heavy(app_entry) and guard.tripped():
            return _guard_refusal(name, guard.start_refusal(app_entry))
        supervisor._stop_app_process(app_entry)
        app_entry["desired_state"] = "running"
        app_entry["restart_count"] = 0
        app_entry["next_restart_at"] = 0.0
        supervisor._spawn_app(app_entry)
        supervisor._persist_apps()
        return jsonify(supervisor._app_public(app_entry))


def _guard_refusal(name: str, reasons: list[str]):
    config.log.warning(f"Refused to start heavy app '{name}': {'; '.join(reasons)}")
    return jsonify({"detail": "memory guard refused the start", "app": name, "reasons": reasons}), 409


def apps_update(name: str):
    """PATCH /apps/<name> {"heavy": bool}: mark an app heavy (governed by the memory guard) or light."""
    err = auth.require_auth()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    if "heavy" not in body:
        return jsonify({"detail": "nothing to update; supported field: heavy"}), 400
    with supervisor._apps_lock:
        app_entry = supervisor._apps.get(name)
        if not app_entry:
            return jsonify({"detail": f"No app named '{name}'."}), 404
        app_entry["heavy"] = bool(body["heavy"])
        supervisor._persist_apps()
        return jsonify(supervisor._app_public(app_entry))


def guard_status():
    err = auth.require_auth()
    if err:
        return err
    return jsonify(guard.status())


def guard_clear():
    err = auth.require_auth()
    if err:
        return err
    was = guard.clear()
    return jsonify({"cleared": was, **guard.status()})


def apps_remove(name: str):
    err = auth.require_auth()
    if err:
        return err
    with supervisor._apps_lock:
        app_entry = supervisor._apps.pop(name, None)
        if not app_entry:
            return jsonify({"detail": f"No app named '{name}'."}), 404
        supervisor._stop_app_process(app_entry)
        supervisor._persist_apps()
    log_path = config.LOGS_DIR / f"{name}.log"
    try:
        log_path.unlink(missing_ok=True)
        log_path.with_suffix(".log.1").unlink(missing_ok=True)
    except OSError:
        pass
    return jsonify({"status": "removed"})


def apps_logs(name: str):
    err = auth.require_auth()
    if err:
        return err
    with supervisor._apps_lock:
        if name not in supervisor._apps:
            return jsonify({"detail": f"No app named '{name}'."}), 404

    log_path = config.LOGS_DIR / f"{name}.log"
    follow = request.args.get("follow") in ("1", "true", "yes")
    try:
        lines_n = int(request.args.get("lines", "200"))
    except ValueError:
        lines_n = 200

    if not follow:
        if not log_path.exists():
            return jsonify({"lines": []})
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            tail = f.readlines()[-lines_n:]
        return jsonify({"lines": [line.rstrip("\n") for line in tail]})

    def stream():
        if not log_path.exists():
            return
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(0, os.SEEK_END)
            while True:
                line = f.readline()
                if line:
                    yield line
                else:
                    with supervisor._apps_lock:
                        still_exists = name in supervisor._apps
                    if not still_exists:
                        break
                    time.sleep(1)

    return Response(stream_with_context(stream()), mimetype="text/plain")


# ── Tunnel & Remote ────────────────────────────────────────────────────────────

def tunnel_status():
    err = auth.require_auth()
    if err:
        return err
    quick = tunnel.get_quick_tunnel_status()
    if quick is not None:
        return jsonify(quick)

    routes = tunnel._find_named_tunnel()
    if routes is not None:
        return jsonify(
            {
                "active": True,
                "url": None,
                "port": None,
                "mode": "named",
                "routes": routes,
            }
        )

    return jsonify({"active": False, "url": None, "port": None, "mode": None, "routes": None})


def tunnel_start():
    err = auth.require_auth()
    if err:
        return err

    body = request.get_json(silent=True) or {}
    port = body.get("port")
    if not isinstance(port, int) or not (1 <= port <= 65535):
        return jsonify({"detail": "port must be an integer between 1 and 65535"}), 400

    data, error = tunnel.start_quick_tunnel(port)
    if error is not None:
        detail, status_code = error
        return jsonify({"detail": detail}), status_code
    return jsonify(data)


def tunnel_stop():
    err = auth.require_auth()
    if err:
        return err
    tunnel.stop_tunnel_process()
    config.log.info("Tunnel stopped.")
    return jsonify({"status": "stopped"})


def remote_status():
    err = auth.require_auth()
    if err:
        return err
    return jsonify(tunnel.get_remote_status_data())


def remote_enable():
    err = auth.require_auth()
    if err:
        return err
    config.AGENT_HOME.mkdir(parents=True, exist_ok=True)
    config.REMOTE_FLAG_FILE.touch()
    ok, detail = tunnel.start_remote_tunnel()
    if not ok:
        return jsonify({"detail": detail}), 500
    return jsonify(tunnel.get_remote_enable_data())


def remote_disable():
    err = auth.require_auth()
    if err:
        return err
    if config.REMOTE_FLAG_FILE.exists():
        config.REMOTE_FLAG_FILE.unlink()
    tunnel.stop_remote_process()
    config.log.info("Remote access disabled.")
    return jsonify({"status": "disabled"})


def dashboard():
    """Public and read-only: it only shows what /public/status returns."""
    return dashboard_mod._DASHBOARD_HTML, 200, dashboard_mod._HTML


def register_routes(flask_app: Flask) -> None:
    flask_app.after_request(_public_cors)
    flask_app.get("/")(root)
    flask_app.get("/ping")(ping)
    flask_app.post("/pair")(pair)
    flask_app.get("/health")(health)
    flask_app.get("/public/status")(public_status)
    flask_app.get("/public/vitals")(public_vitals)
    flask_app.post("/run")(run_command)
    flask_app.get("/apps")(apps_list)
    flask_app.post("/apps")(apps_create)
    flask_app.post("/apps/<name>/start")(apps_start)
    flask_app.post("/apps/<name>/stop")(apps_stop)
    flask_app.post("/apps/<name>/restart")(apps_restart)
    flask_app.delete("/apps/<name>")(apps_remove)
    flask_app.patch("/apps/<name>")(apps_update)
    flask_app.get("/guard")(guard_status)
    flask_app.post("/guard/clear")(guard_clear)
    flask_app.get("/apps/<name>/logs")(apps_logs)
    flask_app.get("/tunnel/status")(tunnel_status)
    flask_app.post("/tunnel/start")(tunnel_start)
    flask_app.post("/tunnel/stop")(tunnel_stop)
    flask_app.get("/remote/status")(remote_status)
    flask_app.post("/remote/enable")(remote_enable)
    flask_app.post("/remote/disable")(remote_disable)
    flask_app.get("/dashboard")(dashboard)
