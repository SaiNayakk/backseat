"""Characterization tests pinning current behavior of backseat.agent."""

import json
import subprocess
import sys
import types
from pathlib import Path

import psutil
import pytest

from backseat import agent


@pytest.fixture(autouse=True)
def isolated_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "AGENT_HOME", tmp_path)
    monkeypatch.setattr(agent, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(agent, "APPS_FILE", tmp_path / "apps.json")
    monkeypatch.setattr(agent, "RUNTIME_FILE", tmp_path / "runtime.json")
    monkeypatch.setattr(agent, "TOKEN_FILE", tmp_path / "token.json")
    monkeypatch.setattr(agent, "REMOTE_FLAG_FILE", tmp_path / "remote_enabled")
    monkeypatch.setattr(agent, "BOOT_SCRIPT_PATH", tmp_path / ".termux" / "boot" / "start-backseat.sh")

    monkeypatch.setattr(agent, "PAIRING_TOKEN", "A1B2C3D4")
    monkeypatch.setattr(agent, "SESSION_TOKEN", "session-secret-token")
    monkeypatch.setattr(agent, "paired", False)
    monkeypatch.setattr(agent, "_pair_attempts", 0)
    monkeypatch.setattr(agent, "_pair_locked_until", 0.0)
    monkeypatch.setattr(agent, "request_count", 0)
    monkeypatch.setattr(agent, "AGENT_PORT", 8080)
    monkeypatch.setattr(agent, "VITALS_ORIGINS", ["https://saiworks.nncs.in"])

    monkeypatch.setattr(agent, "_tunnel_process", None)
    monkeypatch.setattr(agent, "_tunnel_url", None)
    monkeypatch.setattr(agent, "_tunnel_port", None)
    monkeypatch.setattr(agent, "_remote_process", None)
    monkeypatch.setattr(agent, "_remote_url", None)

    agent._status_cache.update(at=0.0, data=None)
    agent._vitals_cache.update(at=0.0, data=None)
    agent._battery_cache.update(at=0.0, data=None)
    agent._apps.clear()
    yield
    agent._apps.clear()


@pytest.fixture
def client():
    return agent.app.test_client()


@pytest.fixture
def auth_headers(monkeypatch):
    monkeypatch.setattr(agent, "paired", True)
    return {"x-backseat-token": agent.SESSION_TOKEN}


# ── Auth & Pairing ─────────────────────────────────────────────────────────────


def test_ping_reflects_paired_state(client, monkeypatch):
    r = client.get("/ping")
    assert r.status_code == 200
    assert r.get_json() == {"status": "ok", "paired": False}

    monkeypatch.setattr(agent, "paired", True)
    r = client.get("/ping")
    assert r.status_code == 200
    assert r.get_json() == {"status": "ok", "paired": True}


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/health"),
        ("POST", "/run"),
        ("GET", "/apps"),
        ("POST", "/apps"),
        ("POST", "/apps/demo/start"),
        ("POST", "/apps/demo/stop"),
        ("POST", "/apps/demo/restart"),
        ("DELETE", "/apps/demo"),
        ("GET", "/apps/demo/logs"),
        ("GET", "/tunnel/status"),
        ("POST", "/tunnel/start"),
        ("POST", "/tunnel/stop"),
        ("GET", "/remote/status"),
        ("POST", "/remote/enable"),
        ("POST", "/remote/disable"),
    ],
)
def test_protected_routes_require_pairing_and_token(client, monkeypatch, method, path):
    r = client.open(path, method=method)
    assert r.status_code == 403
    assert r.get_json() == {"detail": "Agent not yet paired. Run backseat init."}

    monkeypatch.setattr(agent, "paired", True)
    r = client.open(path, method=method)
    assert r.status_code == 401
    assert r.get_json() == {"detail": "Invalid token."}

    r = client.open(path, method=method, headers={"x-backseat-token": "wrong-token"})
    assert r.status_code == 401
    assert r.get_json() == {"detail": "Invalid token."}


def test_pair_success_persists_token_and_blocks_second_client(client):
    r = client.post("/pair", json={"pairing_token": "  a1b2c3d4 ", "ssh_user": "u0_a123"})
    assert r.status_code == 200
    assert r.get_json() == {
        "session_token": agent.SESSION_TOKEN,
        "message": "Paired successfully",
    }
    assert agent.paired is True
    saved = json.loads(agent.TOKEN_FILE.read_text(encoding="utf-8"))
    assert saved == {"session_token": agent.SESSION_TOKEN}

    r2 = client.post("/pair", json={"pairing_token": "A1B2C3D4"})
    assert r2.status_code == 409
    assert r2.get_json() == {"detail": "Already paired."}


def test_pair_lockout_after_max_attempts(client, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(agent.time, "time", lambda: now)

    for attempt in range(1, agent.MAX_PAIR_ATTEMPTS):
        r = client.post("/pair", json={"pairing_token": "BADCODE"})
        assert r.status_code == 403
        assert r.get_json() == {
            "detail": f"Invalid pairing code. {agent.MAX_PAIR_ATTEMPTS - attempt} attempts remaining."
        }

    r = client.post("/pair", json={"pairing_token": "BADCODE"})
    assert r.status_code == 429
    assert r.get_json() == {
        "detail": f"Too many failed attempts. Locked for {agent.PAIR_LOCKOUT_SECONDS}s."
    }

    now = 1020.0
    r_locked = client.post("/pair", json={"pairing_token": agent.PAIRING_TOKEN})
    assert r_locked.status_code == 429
    assert r_locked.get_json() == {"detail": "Too many failed attempts. Try again in 40s."}

    now = 1061.0
    r_ok = client.post("/pair", json={"pairing_token": agent.PAIRING_TOKEN})
    assert r_ok.status_code == 200


def test_load_persisted_token_handles_missing_valid_and_corrupt(monkeypatch):
    agent._load_persisted_token()
    assert agent.paired is False

    agent.TOKEN_FILE.write_text("{not-json", encoding="utf-8")
    agent._load_persisted_token()
    assert agent.paired is False

    agent.TOKEN_FILE.write_text(json.dumps({"session_token": "restored-tok"}), encoding="utf-8")
    agent._load_persisted_token()
    assert agent.paired is True
    assert agent.SESSION_TOKEN == "restored-tok"


# ── Public endpoints, Dashboard & CORS ─────────────────────────────────────────


def test_root_redirects_to_dashboard(client):
    r = client.get("/")
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/dashboard")


def test_dashboard_headers_and_html(client):
    r = client.get("/dashboard")
    assert r.status_code == 200
    assert r.headers["Content-Type"].startswith("text/html")
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Referrer-Policy"] == "no-referrer"
    assert b"Backseat Dashboard" in r.data


def test_public_status_shape_redaction_and_cache(client, monkeypatch):
    monkeypatch.setattr(
        agent,
        "_system_snapshot",
        lambda: {
            "cpu_percent": 12.5,
            "ram_percent": 40.0,
            "ram_used_mb": 1000,
            "ram_total_mb": 2500,
            "storage_percent": 50.0,
            "storage_used_gb": 10.0,
            "storage_total_gb": 20.0,
            "uptime_seconds": 99,
            "processes": [
                {"pid": i, "name": f"p{i}", "cpu_percent": float(i), "mem_percent": 1.0}
                for i in range(10)
            ],
        },
    )
    monkeypatch.setattr(agent, "_battery", lambda: {"percent": 80, "charging": True, "temp_c": 31.2})
    monkeypatch.setattr(
        agent,
        "_find_named_tunnel",
        lambda: [{"hostname": "app.example.com", "port": 3000, "live": True}],
    )
    monkeypatch.setattr(agent, "request_count", 7)

    entry = agent._new_app_entry("web", "python secret.py --key=xyz", "/secret/path")
    entry["status"] = "running"
    entry["pid"] = 4242
    entry["started_at"] = agent.time.time() - 10
    agent._apps["web"] = entry

    r = client.get("/public/status")
    assert r.status_code == 200
    assert r.headers["Cache-Control"] == "no-store"
    body = r.get_json()
    assert len(body["processes"]) == 8
    assert all(set(p) == {"name", "cpu_percent", "mem_percent"} for p in body["processes"])
    assert len(body["apps"]) == 1
    assert set(body["apps"][0]) == {"name", "status", "restart_count", "uptime_seconds"}
    assert body["tunnel"] == {
        "active": True,
        "hostnames": [{"hostname": "app.example.com", "live": True}],
    }
    assert body["battery"] == {"percent": 80, "charging": True, "temp_c": 31.2}
    assert body["request_count"] == 7


def test_public_vitals_shape_and_cors(client, monkeypatch):
    monkeypatch.setattr(agent, "_get_cpu_percent", lambda: 23.6)
    monkeypatch.setattr(agent, "_battery", lambda: None)
    e1 = agent._new_app_entry("a", "cmd1", None)
    e1["status"] = "running"
    e2 = agent._new_app_entry("b", "cmd2", None)
    e2["status"] = "stopped"
    agent._apps["a"] = e1
    agent._apps["b"] = e2

    r = client.get("/public/vitals", headers={"Origin": "https://saiworks.nncs.in"})
    assert r.status_code == 200
    assert r.headers["Cache-Control"] == "public, max-age=30"
    assert r.headers["Access-Control-Allow-Origin"] == "https://saiworks.nncs.in"
    assert "Origin" in r.headers.get("Vary", "")
    assert r.get_json() == {
        "apps_up": 1,
        "apps_total": 2,
        "cpu_percent": 24,
        "server_uptime_seconds": r.get_json()["server_uptime_seconds"],
        "battery": None,
    }

    preflight = client.open(
        "/public/vitals",
        method="OPTIONS",
        headers={
            "Origin": "https://saiworks.nncs.in",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "cache-control, x-custom-blocked, pragma",
        },
    )
    assert preflight.headers.get("Access-Control-Allow-Origin") == "https://saiworks.nncs.in"
    assert preflight.headers.get("Access-Control-Allow-Methods") == "GET, OPTIONS"
    assert preflight.headers.get("Access-Control-Allow-Headers") == "cache-control, pragma"
    assert preflight.headers.get("Access-Control-Max-Age") == "86400"

    disallowed = client.get("/public/vitals", headers={"Origin": "https://evil.example"})
    assert disallowed.headers.get("Access-Control-Allow-Origin") is None

    non_public = client.get("/ping", headers={"Origin": "https://saiworks.nncs.in"})
    assert non_public.headers.get("Access-Control-Allow-Origin") is None


# ── Health & Command Execution ─────────────────────────────────────────────────


def test_health_increments_request_count(client, auth_headers, monkeypatch):
    monkeypatch.setattr(
        agent,
        "_system_snapshot",
        lambda: {
            "cpu_percent": 1.0,
            "ram_percent": 2.0,
            "ram_used_mb": 100,
            "ram_total_mb": 5000,
            "storage_percent": 3.0,
            "storage_used_gb": 1.0,
            "storage_total_gb": 32.0,
            "uptime_seconds": 12,
            "processes": [],
        },
    )
    r = client.get("/health", headers=auth_headers)
    assert r.status_code == 200
    body = r.get_json()
    assert body["request_count"] == 1
    assert "timestamp" in body
    assert body["cpu_percent"] == 1.0


def test_run_command_paths(client, auth_headers, monkeypatch):
    r_missing = client.post("/run", headers=auth_headers, json={})
    assert r_missing.status_code == 400
    assert r_missing.get_json() == {"detail": "command is required"}

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="hello\n", stderr="")

    monkeypatch.setattr(agent.subprocess, "run", fake_run)
    r_ok = client.post("/run", headers=auth_headers, json={"command": "echo hello"})
    assert r_ok.status_code == 200
    assert r_ok.get_json() == {"stdout": "hello\n", "stderr": "", "returncode": 0}
    assert agent.request_count == 2

    def fake_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="sleep 99", timeout=60)

    monkeypatch.setattr(agent.subprocess, "run", fake_timeout)
    r_to = client.post("/run", headers=auth_headers, json={"command": "sleep 99"})
    assert r_to.status_code == 408
    assert r_to.get_json() == {"detail": "Command timed out after 60 seconds."}


def test_battery_parses_and_caches(monkeypatch):
    calls = 0

    def fake_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        return types.SimpleNamespace(
            stdout=json.dumps({"percentage": 87, "status": "CHARGING", "temperature": 33.46})
        )

    now = 500.0
    monkeypatch.setattr(agent.time, "time", lambda: now)
    monkeypatch.setattr(agent.subprocess, "run", fake_run)

    assert agent._battery() == {"percent": 87, "charging": True, "temp_c": 33.5}
    now = 600.0
    assert agent._battery() == {"percent": 87, "charging": True, "temp_c": 33.5}
    assert calls == 1


# ── Managed Apps HTTP routes ───────────────────────────────────────────────────


def test_apps_crud_lifecycle_http(client, auth_headers, monkeypatch):
    def fake_spawn(entry):
        entry["status"] = "running"
        entry["pid"] = 12345
        entry["started_at"] = agent.time.time()

    def fake_stop(entry):
        entry["status"] = "stopped"
        entry["pid"] = None
        entry["_proc"] = None

    monkeypatch.setattr(agent, "_spawn_app", fake_spawn)
    monkeypatch.setattr(agent, "_stop_app_process", fake_stop)
    monkeypatch.setattr(agent, "_is_app_alive", lambda entry: entry["status"] == "running")

    assert client.get("/apps", headers=auth_headers).get_json() == []

    bad_name = client.post("/apps", headers=auth_headers, json={"name": "bad name!", "command": "x"})
    assert bad_name.status_code == 400

    bad_cmd = client.post("/apps", headers=auth_headers, json={"name": "demo", "command": "  "})
    assert bad_cmd.status_code == 400

    created = client.post(
        "/apps",
        headers=auth_headers,
        json={"name": "demo", "command": "python app.py", "cwd": "/tmp/demo"},
    )
    assert created.status_code == 201
    c_body = created.get_json()
    assert c_body["name"] == "demo"
    assert c_body["command"] == "python app.py"
    assert c_body["cwd"] == "/tmp/demo"
    assert c_body["status"] == "running"
    assert c_body["desired_state"] == "running"
    assert c_body["pid"] == 12345

    persisted = json.loads(agent.APPS_FILE.read_text(encoding="utf-8"))
    assert persisted == [
        {"name": "demo", "command": "python app.py", "cwd": "/tmp/demo", "desired_state": "running"}
    ]

    dup = client.post("/apps", headers=auth_headers, json={"name": "demo", "command": "x"})
    assert dup.status_code == 409

    listed = client.get("/apps", headers=auth_headers)
    assert listed.status_code == 200
    assert len(listed.get_json()) == 1

    stopped = client.post("/apps/demo/stop", headers=auth_headers)
    assert stopped.status_code == 200
    assert stopped.get_json()["desired_state"] == "stopped"
    assert stopped.get_json()["status"] == "stopped"

    agent._apps["demo"]["restart_count"] = 4
    agent._apps["demo"]["next_restart_at"] = 999999.0
    started = client.post("/apps/demo/start", headers=auth_headers)
    assert started.status_code == 200
    assert started.get_json()["desired_state"] == "running"
    assert started.get_json()["restart_count"] == 0
    assert started.get_json()["status"] == "running"

    agent._apps["demo"]["restart_count"] = 2
    restarted = client.post("/apps/demo/restart", headers=auth_headers)
    assert restarted.status_code == 200
    assert restarted.get_json()["restart_count"] == 0
    assert restarted.get_json()["status"] == "running"

    agent.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    (agent.LOGS_DIR / "demo.log").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (agent.LOGS_DIR / "demo.log.1").write_text("old\n", encoding="utf-8")

    logs = client.get("/apps/demo/logs?lines=2", headers=auth_headers)
    assert logs.status_code == 200
    assert logs.get_json() == {"lines": ["line2", "line3"]}

    logs_bad = client.get("/apps/demo/logs?lines=bad", headers=auth_headers)
    assert logs_bad.status_code == 200
    assert logs_bad.get_json() == {"lines": ["line1", "line2", "line3"]}

    removed = client.delete("/apps/demo", headers=auth_headers)
    assert removed.status_code == 200
    assert removed.get_json() == {"status": "removed"}
    assert not (agent.LOGS_DIR / "demo.log").exists()
    assert not (agent.LOGS_DIR / "demo.log.1").exists()
    assert json.loads(agent.APPS_FILE.read_text(encoding="utf-8")) == []


def test_apps_missing_returns_404(client, auth_headers):
    for method, path in [
        ("POST", "/apps/nope/start"),
        ("POST", "/apps/nope/stop"),
        ("POST", "/apps/nope/restart"),
        ("DELETE", "/apps/nope"),
        ("GET", "/apps/nope/logs"),
    ]:
        r = client.open(path, method=method, headers=auth_headers)
        assert r.status_code == 404
        assert r.get_json() == {"detail": "No app named 'nope'."}


# ── Supervision, Config & Watchdog ─────────────────────────────────────────────


def test_persistence_helpers_and_log_rotation(tmp_path):
    assert agent._load_apps_file() == []
    agent.APPS_FILE.write_text("bad json", encoding="utf-8")
    assert agent._load_apps_file() == []

    assert agent._load_runtime() == {}
    agent.RUNTIME_FILE.write_text("bad json", encoding="utf-8")
    assert agent._load_runtime() == {}

    log_file = tmp_path / "app.log"
    log_file.write_bytes(b"x" * (agent.MAX_LOG_BYTES + 1))
    agent._rotate_log_if_needed(log_file)
    assert not log_file.exists()
    assert (tmp_path / "app.log.1").exists()


def test_shell_command_and_proc_matching(tmp_path):
    app_no_cwd = agent._new_app_entry("a", "python server.py", None)
    assert agent._shell_command(app_no_cwd) == "python server.py"
    assert agent._proc_matches_app(app_no_cwd, None, "python server.py --port 8000") is True
    assert agent._proc_matches_app(app_no_cwd, None, "python other.py") is False

    app_dir = tmp_path / "my app"
    app_dir.mkdir()
    app_with_cwd = agent._new_app_entry("b", "npm start", str(app_dir))
    assert "cd " in agent._shell_command(app_with_cwd)
    assert "( npm start )" in agent._shell_command(app_with_cwd)
    assert agent._proc_matches_app(app_with_cwd, str(app_dir), "unrelated") is True
    assert agent._proc_matches_app(app_with_cwd, str(tmp_path), "npm start") is False


def test_is_app_alive_with_proc_and_psutil(monkeypatch):
    entry = agent._new_app_entry("a", "python run.py", None)
    entry["_proc"] = types.SimpleNamespace(poll=lambda: None)
    assert agent._is_app_alive(entry) is True
    entry["_proc"] = types.SimpleNamespace(poll=lambda: 1)
    assert agent._is_app_alive(entry) is False

    entry["_proc"] = None
    entry["pid"] = 99999
    monkeypatch.setattr(agent.psutil, "pid_exists", lambda pid: False)
    assert agent._is_app_alive(entry) is False

    monkeypatch.setattr(agent.psutil, "pid_exists", lambda pid: True)

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def cmdline(self):
            return ["python", "run.py"]

        def cwd(self):
            raise psutil.AccessDenied(self.pid)

    monkeypatch.setattr(agent.psutil, "Process", FakeProc)
    assert agent._is_app_alive(entry) is True


def test_load_and_start_apps_handles_stopped_invalid_and_spawn(monkeypatch):
    entries = [
        {"name": "invalid name", "command": "echo 1", "desired_state": "running"},
        {"name": "paused", "command": "echo 2", "desired_state": "stopped"},
        {"name": "fresh", "command": "unique-fresh-cmd", "desired_state": "running"},
    ]
    agent.APPS_FILE.write_text(json.dumps(entries), encoding="utf-8")

    spawned = []
    monkeypatch.setattr(agent.psutil, "process_iter", lambda attrs: [])
    monkeypatch.setattr(agent, "_spawn_app", lambda a: spawned.append(a["name"]))

    agent._load_and_start_apps()
    assert "invalid name" not in agent._apps
    assert agent._apps["paused"]["status"] == "stopped"
    assert spawned == ["fresh"]


def test_watchdog_loop_restarts_crashed_and_resets_stable(monkeypatch):
    class StopLoop(BaseException):
        pass

    now = 1000.0
    monkeypatch.setattr(agent.time, "time", lambda: now)
    monkeypatch.setattr(agent, "WATCHDOG_INTERVAL", 0)

    sleeps = 0

    def fake_sleep(_):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 2:
            raise StopLoop()

    monkeypatch.setattr(agent.time, "sleep", fake_sleep)

    stable_app = agent._new_app_entry("stable", "cmd1", None)
    stable_app["status"] = "running"
    stable_app["restart_count"] = 3
    stable_app["started_at"] = now - (agent.STABLE_AFTER_SECONDS + 5)

    crashed_app = agent._new_app_entry("crashed", "cmd2", None)
    crashed_app["status"] = "running"
    crashed_app["pid"] = 555

    stopped_app = agent._new_app_entry("stopped", "cmd3", None)
    stopped_app["desired_state"] = "stopped"

    agent._apps.update(stable=stable_app, crashed=crashed_app, stopped=stopped_app)

    spawned = []

    def fake_alive(a):
        return a["name"] == "stable"

    def fake_spawn(a):
        spawned.append(a["name"])
        a["pid"] = 666
        a["status"] = "running"
        a["started_at"] = now

    monkeypatch.setattr(agent, "_is_app_alive", fake_alive)
    monkeypatch.setattr(agent, "_spawn_app", fake_spawn)

    with pytest.raises(StopLoop):
        agent._watchdog_loop()

    assert stable_app["restart_count"] == 0
    assert crashed_app["restart_count"] == 1
    assert crashed_app["next_restart_at"] == now + 2
    assert spawned == ["crashed"]  # second tick skips due to cooldown


# ── Tunnel & Remote Access ─────────────────────────────────────────────────────


def test_parse_ingress_and_find_named_tunnel(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yml"
    cfg.write_text(
        "ingress:\n"
        "  - hostname: api.example.com\n"
        "    service: http://localhost:3000\n"
        "  - hostname: web.example.com\n"
        "    service: https://localhost:8443\n"
        "  - service: http_status:404\n",
        encoding="utf-8",
    )
    assert agent._parse_ingress(cfg.read_text(encoding="utf-8")) == [
        ("api.example.com", 3000),
        ("web.example.com", 8443),
    ]

    entry = agent._new_app_entry(
        "cf", f"cloudflared tunnel --config {cfg} run mytunnel", None
    )
    entry["status"] = "running"
    agent._apps["cf"] = entry
    monkeypatch.setattr(agent, "_is_app_alive", lambda a: True)
    monkeypatch.setattr(agent, "_check_port_live", lambda port: port == 3000)

    assert agent._find_named_tunnel() == [
        {"hostname": "api.example.com", "port": 3000, "live": True},
        {"hostname": "web.example.com", "port": 8443, "live": False},
    ]


def test_tunnel_endpoints(client, auth_headers, monkeypatch):
    monkeypatch.setattr(agent, "_find_named_tunnel", lambda: None)
    r_idle = client.get("/tunnel/status", headers=auth_headers)
    assert r_idle.status_code == 200
    assert r_idle.get_json() == {
        "active": False,
        "url": None,
        "port": None,
        "mode": None,
        "routes": None,
    }

    r_bad = client.post("/tunnel/start", headers=auth_headers, json={"port": 70000})
    assert r_bad.status_code == 400
    assert r_bad.get_json() == {"detail": "port must be an integer between 1 and 65535"}

    def raise_missing(*args, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr(agent.subprocess, "Popen", raise_missing)
    r_missing = client.post("/tunnel/start", headers=auth_headers, json={"port": 3000})
    assert r_missing.status_code == 500
    assert "cloudflared not found" in r_missing.get_json()["detail"]

    class FakeTunnelProc:
        def __init__(self):
            self.stderr = ["2026-01-01 INF https://fast-demo.trycloudflare.com\n"]
            self.returncode = None

        def poll(self):
            return None

        def terminate(self):
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(agent.subprocess, "Popen", lambda *a, **kw: FakeTunnelProc())
    r_start = client.post("/tunnel/start", headers=auth_headers, json={"port": 3000})
    assert r_start.status_code == 200
    assert r_start.get_json() == {
        "active": True,
        "url": "https://fast-demo.trycloudflare.com",
        "port": 3000,
    }

    r_active = client.get("/tunnel/status", headers=auth_headers)
    assert r_active.status_code == 200
    assert r_active.get_json() == {
        "active": True,
        "url": "https://fast-demo.trycloudflare.com",
        "port": 3000,
        "mode": "quick",
        "routes": None,
    }

    r_stop = client.post("/tunnel/stop", headers=auth_headers)
    assert r_stop.status_code == 200
    assert r_stop.get_json() == {"status": "stopped"}
    assert agent._tunnel_process is None


def test_remote_endpoints(client, auth_headers, monkeypatch):
    r_off = client.get("/remote/status", headers=auth_headers)
    assert r_off.status_code == 200
    assert r_off.get_json() == {"active": False, "url": None}

    monkeypatch.setattr(agent, "start_remote_tunnel", lambda: (False, "cloudflared missing"))
    r_fail = client.post("/remote/enable", headers=auth_headers)
    assert r_fail.status_code == 500
    assert r_fail.get_json() == {"detail": "cloudflared missing"}
    assert agent.REMOTE_FLAG_FILE.exists()

    def fake_remote_start():
        proc = types.SimpleNamespace(poll=lambda: None)
        agent._remote_process = proc
        agent._remote_url = "https://remote-demo.trycloudflare.com"
        return True, None

    monkeypatch.setattr(agent, "start_remote_tunnel", fake_remote_start)
    r_ok = client.post("/remote/enable", headers=auth_headers)
    assert r_ok.status_code == 200
    assert r_ok.get_json() == {
        "active": True,
        "url": "https://remote-demo.trycloudflare.com",
    }

    monkeypatch.setattr(agent, "stop_remote_process", lambda: setattr(agent, "_remote_process", None))
    r_dis = client.post("/remote/disable", headers=auth_headers)
    assert r_dis.status_code == 200
    assert r_dis.get_json() == {"status": "disabled"}
    assert not agent.REMOTE_FLAG_FILE.exists()


# ── Boot script & CLI flags ────────────────────────────────────────────────────


def test_install_boot_script_and_main_flags(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["backseat-agent", "--install-boot"])
    agent.main()
    content = agent.BOOT_SCRIPT_PATH.read_text(encoding="utf-8")
    assert "#!/data/data/com.termux/files/usr/bin/sh" in content
    assert "termux-wake-lock" in content
    assert "backseat-agent" in content

    agent.TOKEN_FILE.write_text(json.dumps({"session_token": "old"}), encoding="utf-8")
    agent.REMOTE_FLAG_FILE.touch()

    ran = {}
    monkeypatch.setattr(sys, "argv", ["backseat-agent", "--reset-pairing"])
    monkeypatch.setenv("BACKSEAT_PORT", "9091")
    monkeypatch.setattr(agent, "check_dependencies", lambda: None)
    monkeypatch.setattr(agent, "_load_and_start_apps", lambda: None)
    monkeypatch.setattr(agent, "get_local_ip", lambda: "192.168.1.42")
    monkeypatch.setattr(agent, "show_pairing_info", lambda ip, port, already_paired: ran.update(ip=ip, port=port, already_paired=already_paired))
    monkeypatch.setattr(agent, "_watchdog_loop", lambda: None)
    monkeypatch.setattr(agent, "start_remote_tunnel", lambda: (True, None))
    monkeypatch.setattr(agent.app, "run", lambda **kw: ran.update(app_run=kw))

    agent.main()
    assert not agent.TOKEN_FILE.exists()
    assert agent.AGENT_PORT == 9091
    assert ran["ip"] == "192.168.1.42"
    assert ran["port"] == 9091
    assert ran["already_paired"] is False
    assert ran["app_run"] == {"host": "0.0.0.0", "port": 9091, "threaded": True}


def test_save_token_overwrites_atomically_and_is_owner_only(monkeypatch):
    agent.TOKEN_FILE.write_text("old", encoding="utf-8")
    monkeypatch.setattr(agent, "SESSION_TOKEN", "tok-1")
    agent._save_token()
    monkeypatch.setattr(agent, "SESSION_TOKEN", "tok-2")
    agent._save_token()
    assert json.loads(agent.TOKEN_FILE.read_text(encoding="utf-8")) == {"session_token": "tok-2"}
    assert not agent.TOKEN_FILE.with_suffix(".tmp").exists()
    if sys.platform != "win32":
        assert agent.TOKEN_FILE.stat().st_mode & 0o777 == 0o600
