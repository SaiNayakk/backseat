"""Contract tests wiring backseat.health (and CLI) directly to backseat.agent."""

import subprocess
import types

import httpx
import pytest
from typer.testing import CliRunner

from backseat import agent, cli, config as backseat_config, health
from backseat.config import BackseatConfig, BackseatError, PhoneConnection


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
    monkeypatch.setattr(agent, "SESSION_TOKEN", "contract-session-token")
    monkeypatch.setattr(agent, "paired", False)
    monkeypatch.setattr(agent, "_pair_attempts", 0)
    monkeypatch.setattr(agent, "_pair_locked_until", 0.0)
    monkeypatch.setattr(agent, "request_count", 0)
    monkeypatch.setattr(agent, "AGENT_PORT", 8080)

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
def flask_client():
    return agent.app.test_client()


@pytest.fixture
def bridge(flask_client, monkeypatch):
    """Route health.py's httpx calls directly into Flask's test_client without a network."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii")
        resp = flask_client.open(
            path,
            method=request.method,
            headers=dict(request.headers),
            data=request.content,
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=list(resp.headers.items()),
            content=resp.get_data(),
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(health.httpx, "get", http_client.get)
    monkeypatch.setattr(health.httpx, "post", http_client.post)
    monkeypatch.setattr(health.httpx, "delete", http_client.delete)
    monkeypatch.setattr(health.httpx, "stream", http_client.stream)
    monkeypatch.setattr(health, "_lan_reachable", lambda conn, timeout=0.5: False)
    try:
        yield http_client
    finally:
        http_client.close()


@pytest.fixture
def conn(bridge, flask_client):
    pair_resp = flask_client.post(
        "/pair",
        json={"pairing_token": agent.PAIRING_TOKEN, "ssh_user": "u0_a123"},
    )
    assert pair_resp.status_code == 200
    session_token = pair_resp.get_json()["session_token"]
    return PhoneConnection(
        name="phone",
        ip="127.0.0.1",
        port=8080,
        user="u0_a123",
        auth_method="key",
        agent_token=session_token,
    )


@pytest.fixture
def stub_app_spawning(monkeypatch):
    pids = iter(range(12000, 12100))

    def fake_spawn(entry):
        entry["status"] = "running"
        entry["pid"] = next(pids)
        entry["started_at"] = agent.time.time()

    def fake_stop(entry):
        entry["status"] = "stopped"
        entry["pid"] = None
        entry["_proc"] = None

    monkeypatch.setattr(agent, "_spawn_app", fake_spawn)
    monkeypatch.setattr(agent, "_stop_app_process", fake_stop)
    monkeypatch.setattr(agent, "_is_app_alive", lambda entry: entry["status"] == "running")


class _FakeCloudflaredProc:
    def __init__(self, url: str):
        self.stderr = [f"2026-01-01 INF {url}\n"]
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        return 0


def test_ping_contract(bridge):
    unpaired_conn = PhoneConnection(
        name="phone",
        ip="127.0.0.1",
        port=8080,
        user="u0_a123",
        auth_method="key",
    )
    assert health.ping(unpaired_conn) is True

    agent.paired = True
    assert health.ping(unpaired_conn) is True


def test_get_health_contract(conn):
    snap = health.get_health(conn)
    assert isinstance(snap, health.HealthSnapshot)
    assert snap.request_count == 1
    assert snap.ram_total_mb >= snap.ram_used_mb >= 0
    assert snap.storage_total_gb >= snap.storage_used_gb >= 0
    assert snap.uptime_seconds >= 0
    assert snap.timestamp
    assert all(isinstance(p, health.ProcessInfo) for p in snap.processes)


def test_run_command_contract(conn, monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="warn\n")

    monkeypatch.setattr(subprocess, "run", fake_run)

    res = health.run_command(conn, "echo ok")
    assert isinstance(res, health.CommandResult)
    assert res.stdout == "ok\n"
    assert res.stderr == "warn\n"
    assert res.returncode == 0


def test_tunnel_lifecycle_contract(conn, monkeypatch):
    monkeypatch.setattr(agent, "_find_named_tunnel", lambda: None)

    idle = health.get_tunnel_status(conn)
    assert isinstance(idle, health.TunnelStatus)
    assert idle.active is False
    assert idle.url is None
    assert idle.port is None
    assert idle.mode is None
    assert idle.routes is None

    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *a, **kw: _FakeCloudflaredProc("https://contract-tunnel.trycloudflare.com"),
    )
    started = health.start_tunnel(conn, 3000)
    assert isinstance(started, health.TunnelStatus)
    assert started.active is True
    assert started.url == "https://contract-tunnel.trycloudflare.com"
    assert started.port == 3000

    active = health.get_tunnel_status(conn)
    assert isinstance(active, health.TunnelStatus)
    assert active.active is True
    assert active.url == "https://contract-tunnel.trycloudflare.com"
    assert active.port == 3000
    assert active.mode == "quick"

    health.stop_tunnel(conn)
    after_stop = health.get_tunnel_status(conn)
    assert after_stop.active is False


def test_named_tunnel_status_contract(conn, stub_app_spawning, tmp_path, monkeypatch):
    cfg = tmp_path / "cloudflared.yml"
    cfg.write_text(
        "ingress:\n"
        "  - hostname: api.example.com\n"
        "    service: http://localhost:3000\n"
        "  - service: http_status:404\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(agent, "_check_port_live", lambda port: port == 3000)

    health.create_app(conn, "cf", f"cloudflared tunnel --config {cfg} run demo")
    status = health.get_tunnel_status(conn)
    assert isinstance(status, health.TunnelStatus)
    assert status.active is True
    assert status.mode == "named"
    assert status.routes == [
        health.TunnelRoute(hostname="api.example.com", port=3000, live=True)
    ]


def test_remote_lifecycle_contract(conn, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 0))
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *a, **kw: _FakeCloudflaredProc("https://contract-remote.trycloudflare.com"),
    )

    initial = health.get_remote_status(conn)
    assert isinstance(initial, health.RemoteStatus)
    assert initial.active is False
    assert initial.url is None

    enabled = health.enable_remote(conn)
    assert isinstance(enabled, health.RemoteStatus)
    assert enabled.active is True
    assert enabled.url == "https://contract-remote.trycloudflare.com"

    active = health.get_remote_status(conn)
    assert active.active is True
    assert active.url == "https://contract-remote.trycloudflare.com"

    health.disable_remote(conn)
    disabled = health.get_remote_status(conn)
    assert disabled.active is False
    assert disabled.url is None


def test_apps_lifecycle_and_logs_contract(conn, stub_app_spawning):
    assert health.list_apps(conn) == []

    created = health.create_app(conn, "web", "python app.py", cwd="/tmp/web")
    assert isinstance(created, health.AppInfo)
    assert created.name == "web"
    assert created.command == "python app.py"
    assert created.cwd == "/tmp/web"
    assert created.status == "running"
    assert created.desired_state == "running"
    assert created.pid is not None
    assert created.restart_count == 0

    with pytest.raises(BackseatError):
        health.create_app(conn, "web", "python app.py")

    listed = health.list_apps(conn)
    assert len(listed) == 1
    assert listed[0].name == "web"
    assert listed[0].status == "running"

    stopped = health.stop_app(conn, "web")
    assert isinstance(stopped, health.AppInfo)
    assert stopped.status == "stopped"
    assert stopped.desired_state == "stopped"
    assert stopped.pid is None

    agent._apps["web"]["restart_count"] = 3
    started = health.start_app(conn, "web")
    assert isinstance(started, health.AppInfo)
    assert started.status == "running"
    assert started.desired_state == "running"
    assert started.restart_count == 0

    agent._apps["web"]["restart_count"] = 2
    restarted = health.restart_app(conn, "web")
    assert isinstance(restarted, health.AppInfo)
    assert restarted.status == "running"
    assert restarted.desired_state == "running"
    assert restarted.restart_count == 0

    assert health.get_app_logs(conn, "web") == []
    assert list(health.stream_app_logs(conn, "web")) == []

    agent.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    (agent.LOGS_DIR / "web.log").write_text("line1\nline2\nline3\n", encoding="utf-8")
    assert health.get_app_logs(conn, "web", lines=2) == ["line2", "line3"]

    health.remove_app(conn, "web")
    assert health.list_apps(conn) == []

    with pytest.raises(BackseatError):
        health.start_app(conn, "web")


def test_apps_response_contains_all_required_appinfo_fields(conn, flask_client, stub_app_spawning):
    health.create_app(conn, "api", "python server.py")

    resp = flask_client.get("/apps", headers={"x-backseat-token": conn.agent_token})
    assert resp.status_code == 200
    payload = resp.get_json()
    assert len(payload) == 1

    required_fields = {
        name for name, field in health.AppInfo.model_fields.items() if field.is_required()
    }
    assert required_fields <= set(payload[0].keys())


def test_cli_apps_list_renders_table_via_bridge(conn, stub_app_spawning, tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(backseat_config, "CONFIG_PATH", cfg_path)
    backseat_config.save_config(
        BackseatConfig(connections=[conn], default_connection=conn.name)
    )

    health.create_app(conn, "web", "python -m http.server 8000")
    health.create_app(conn, "worker", "python worker.py")
    health.stop_app(conn, "worker")

    runner = CliRunner()
    result = runner.invoke(cli.app, ["apps", "list"])
    assert result.exit_code == 0, result.output
    assert "web" in result.output
    assert "running" in result.output
    assert "worker" in result.output
    assert "stopped" in result.output
