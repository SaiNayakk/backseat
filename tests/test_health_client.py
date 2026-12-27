import json
import socket

import httpx
import pytest

from backseat import config, health
from backseat.config import BackseatConfig, BackseatError, PhoneConnection, load_config, save_config
from backseat.health import (
    AppInfo,
    CommandResult,
    HealthSnapshot,
    RemoteStatus,
    TunnelStatus,
    create_app,
    disable_remote,
    enable_remote,
    get_app_logs,
    get_health,
    get_remote_status,
    get_tunnel_status,
    list_apps,
    ping,
    remove_app,
    restart_app,
    run_command,
    start_app,
    start_tunnel,
    stop_app,
    stop_tunnel,
    stream_app_logs,
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def fail_connect(*args, **kwargs):
        raise OSError("network disabled in tests")

    monkeypatch.setattr(socket, "create_connection", fail_connect)


@pytest.fixture
def conn():
    return PhoneConnection(
        name="phone",
        ip="192.168.1.50",
        port=8080,
        ssh_port=8022,
        user="u0_a100",
        auth_method="password",
        agent_token="secret-token-123",
    )


def _install_mock_transport(monkeypatch, handler):
    recorded: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return handler(request)

    client = httpx.Client(transport=httpx.MockTransport(wrapped))
    monkeypatch.setattr(health._http, "get", client.get)
    monkeypatch.setattr(health._http, "post", client.post)
    monkeypatch.setattr(health._http, "delete", client.delete)
    monkeypatch.setattr(health._http, "stream", client.stream)
    return recorded


def _health_payload():
    return {
        "cpu_percent": 22.5,
        "ram_percent": 48.0,
        "ram_used_mb": 1920,
        "ram_total_mb": 4000,
        "storage_percent": 61.2,
        "storage_used_gb": 73.4,
        "storage_total_gb": 120.0,
        "uptime_seconds": 3600,
        "request_count": 17,
        "processes": [
            {"pid": 101, "name": "python", "cpu_percent": 5.2, "mem_percent": 3.1}
        ],
        "timestamp": "2026-12-18T00:00:00Z",
    }


def _app_payload(name="api", status="running"):
    return {
        "name": name,
        "command": "uvicorn app:app",
        "cwd": "/data/data/com.termux/files/home/api",
        "status": status,
        "pid": 4321 if status == "running" else None,
        "uptime_seconds": 120 if status == "running" else None,
        "restart_count": 1,
        "desired_state": "running" if status == "running" else "stopped",
    }


# ── ping ──────────────────────────────────────────────────────────────────────


def test_ping_returns_true_on_200(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch, lambda req: httpx.Response(200, json={"status": "ok"})
    )

    assert ping(conn) is True
    assert len(reqs) == 1
    assert reqs[0].method == "GET"
    assert reqs[0].url.path == "/ping"


def test_ping_returns_false_on_non_200(monkeypatch, conn):
    _install_mock_transport(monkeypatch, lambda req: httpx.Response(503))
    assert ping(conn) is False


@pytest.mark.parametrize(
    "exc_cls",
    [httpx.ConnectError, httpx.ReadTimeout],
)
def test_ping_returns_false_on_network_error(monkeypatch, conn, exc_cls):
    def handler(req: httpx.Request) -> httpx.Response:
        raise exc_cls("boom", request=req)

    _install_mock_transport(monkeypatch, handler)
    assert ping(conn) is False


# ── health & run ──────────────────────────────────────────────────────────────


def test_get_health_success(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch, lambda req: httpx.Response(200, json=_health_payload())
    )

    snap = get_health(conn)

    assert isinstance(snap, HealthSnapshot)
    assert snap.cpu_percent == 22.5
    assert snap.processes[0].name == "python"
    assert reqs[0].method == "GET"
    assert reqs[0].url.path == "/health"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"


def test_run_command_success(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch,
        lambda req: httpx.Response(
            200, json={"stdout": "hello\n", "stderr": "", "returncode": 0}
        ),
    )

    res = run_command(conn, "echo hello")

    assert isinstance(res, CommandResult)
    assert res.stdout == "hello\n"
    assert res.returncode == 0
    assert reqs[0].method == "POST"
    assert reqs[0].url.path == "/run"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"
    assert json.loads(reqs[0].content) == {"command": "echo hello"}


def test_run_command_timeout_raises_backseat_error(monkeypatch, conn):
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=req)

    _install_mock_transport(monkeypatch, handler)

    with pytest.raises(BackseatError, match="60 seconds"):
        run_command(conn, "sleep 120")


# ── tunnel & remote ───────────────────────────────────────────────────────────


def test_get_tunnel_status_quick_and_named(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={
                "active": True,
                "mode": "named",
                "routes": [{"hostname": "api.example.com", "port": 8000, "live": True}],
            },
        ),
    )

    status = get_tunnel_status(conn)

    assert isinstance(status, TunnelStatus)
    assert status.active is True
    assert status.mode == "named"
    assert status.routes is not None
    assert status.routes[0].hostname == "api.example.com"
    assert status.routes[0].live is True
    assert reqs[0].method == "GET"
    assert reqs[0].url.path == "/tunnel/status"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"


def test_start_tunnel_success(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={
                "active": True,
                "url": "https://abc.trycloudflare.com",
                "port": 3000,
                "mode": "quick",
            },
        ),
    )

    status = start_tunnel(conn, 3000)

    assert isinstance(status, TunnelStatus)
    assert status.url == "https://abc.trycloudflare.com"
    assert status.port == 3000
    assert reqs[0].method == "POST"
    assert reqs[0].url.path == "/tunnel/start"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"
    assert json.loads(reqs[0].content) == {"port": 3000}


def test_stop_tunnel_success(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch, lambda req: httpx.Response(200, json={"stopped": True})
    )

    stop_tunnel(conn)

    assert reqs[0].method == "POST"
    assert reqs[0].url.path == "/tunnel/stop"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"


def test_remote_status_enable_disable(monkeypatch, conn):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/remote/status":
            return httpx.Response(200, json={"active": False, "url": None})
        if req.url.path == "/remote/enable":
            return httpx.Response(
                200, json={"active": True, "url": "https://rem.trycloudflare.com"}
            )
        if req.url.path == "/remote/disable":
            return httpx.Response(200, json={"active": False})
        raise AssertionError(f"unexpected path: {req.url.path}")

    reqs = _install_mock_transport(monkeypatch, handler)

    st = get_remote_status(conn)
    assert isinstance(st, RemoteStatus)
    assert st.active is False

    en = enable_remote(conn)
    assert isinstance(en, RemoteStatus)
    assert en.active is True
    assert en.url == "https://rem.trycloudflare.com"

    disable_remote(conn)

    assert [(r.method, r.url.path) for r in reqs] == [
        ("GET", "/remote/status"),
        ("POST", "/remote/enable"),
        ("POST", "/remote/disable"),
    ]
    assert all(r.headers["x-backseat-token"] == "secret-token-123" for r in reqs)


# ── apps ──────────────────────────────────────────────────────────────────────


def test_create_app_success_and_conflict(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch, lambda req: httpx.Response(201, json=_app_payload("web"))
    )

    app_info = create_app(conn, "web", "uvicorn app:app", cwd="/tmp/web")

    assert isinstance(app_info, AppInfo)
    assert app_info.name == "web"
    assert reqs[0].method == "POST"
    assert reqs[0].url.path == "/apps"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"
    assert json.loads(reqs[0].content) == {
        "name": "web",
        "command": "uvicorn app:app",
        "cwd": "/tmp/web",
    }

    _install_mock_transport(
        monkeypatch,
        lambda req: httpx.Response(409, json={"detail": "App 'web' already exists."}),
    )
    with pytest.raises(BackseatError, match="already exists"):
        create_app(conn, "web", "uvicorn app:app")


def test_list_apps_success(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch,
        lambda req: httpx.Response(200, json=[_app_payload("a"), _app_payload("b", "stopped")]),
    )

    apps = list_apps(conn)

    assert len(apps) == 2
    assert all(isinstance(a, AppInfo) for a in apps)
    assert [a.name for a in apps] == ["a", "b"]
    assert reqs[0].method == "GET"
    assert reqs[0].url.path == "/apps"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"


@pytest.mark.parametrize(
    "fn,action,status",
    [
        (start_app, "start", "running"),
        (stop_app, "stop", "stopped"),
        (restart_app, "restart", "running"),
    ],
)
def test_app_lifecycle_actions(monkeypatch, conn, fn, action, status):
    reqs = _install_mock_transport(
        monkeypatch, lambda req: httpx.Response(200, json=_app_payload("api", status))
    )

    res = fn(conn, "api")

    assert isinstance(res, AppInfo)
    assert res.status == status
    assert reqs[0].method == "POST"
    assert reqs[0].url.path == f"/apps/api/{action}"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"

    _install_mock_transport(
        monkeypatch, lambda req: httpx.Response(404, json={"detail": "not found"})
    )
    with pytest.raises(BackseatError, match="No app named 'api'"):
        fn(conn, "api")


def test_remove_app_success_and_404(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch, lambda req: httpx.Response(200, json={"removed": True})
    )

    remove_app(conn, "api")

    assert reqs[0].method == "DELETE"
    assert reqs[0].url.path == "/apps/api"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"

    _install_mock_transport(monkeypatch, lambda req: httpx.Response(404))
    with pytest.raises(BackseatError, match="No app named 'api'"):
        remove_app(conn, "api")


def test_get_app_logs_success_and_404(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch,
        lambda req: httpx.Response(200, json={"lines": ["line 1", "line 2"]}),
    )

    lines = get_app_logs(conn, "api", lines=50)

    assert lines == ["line 1", "line 2"]
    assert reqs[0].method == "GET"
    assert reqs[0].url.path == "/apps/api/logs"
    assert reqs[0].url.params["lines"] == "50"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"

    _install_mock_transport(monkeypatch, lambda req: httpx.Response(404))
    with pytest.raises(BackseatError, match="No app named 'api'"):
        get_app_logs(conn, "api")


def test_stream_app_logs_success_and_404(monkeypatch, conn):
    reqs = _install_mock_transport(
        monkeypatch,
        lambda req: httpx.Response(200, content=b"one\ntwo\n"),
    )

    lines = list(stream_app_logs(conn, "api"))

    assert lines == ["one", "two"]
    assert reqs[0].method == "GET"
    assert reqs[0].url.path == "/apps/api/logs"
    assert reqs[0].url.params["follow"] == "1"
    assert reqs[0].headers["x-backseat-token"] == "secret-token-123"

    _install_mock_transport(monkeypatch, lambda req: httpx.Response(404))
    with pytest.raises(BackseatError, match="No app named 'api'"):
        list(stream_app_logs(conn, "api"))


def test_stream_app_logs_http_error_raises_backseat_error(monkeypatch, conn):
    _install_mock_transport(
        monkeypatch,
        lambda req: httpx.Response(401, stream=httpx.ByteStream(b"Unauthorized")),
    )
    with pytest.raises(BackseatError, match="401"):
        list(stream_app_logs(conn, "api"))


# ── uniform error translation across endpoints ────────────────────────────────


@pytest.mark.parametrize(
    "call",
    [
        lambda c: get_health(c),
        lambda c: run_command(c, "id"),
        lambda c: get_tunnel_status(c),
        lambda c: start_tunnel(c, 8000),
        lambda c: stop_tunnel(c),
        lambda c: get_remote_status(c),
        lambda c: enable_remote(c),
        lambda c: disable_remote(c),
        lambda c: create_app(c, "api", "echo hi"),
        lambda c: list_apps(c),
        lambda c: start_app(c, "api"),
        lambda c: stop_app(c, "api"),
        lambda c: restart_app(c, "api"),
        lambda c: remove_app(c, "api"),
        lambda c: get_app_logs(c, "api"),
    ],
)
@pytest.mark.parametrize("status_code", [401, 500, 503])
def test_http_errors_become_backseat_error(monkeypatch, conn, call, status_code):
    _install_mock_transport(
        monkeypatch, lambda req: httpx.Response(status_code, text="error body")
    )

    with pytest.raises(BackseatError, match=str(status_code)):
        call(conn)


@pytest.mark.parametrize(
    "call",
    [
        lambda c: get_health(c),
        lambda c: run_command(c, "id"),
        lambda c: get_tunnel_status(c),
        lambda c: start_tunnel(c, 8000),
        lambda c: stop_tunnel(c),
        lambda c: get_remote_status(c),
        lambda c: enable_remote(c),
        lambda c: disable_remote(c),
        lambda c: create_app(c, "api", "echo hi"),
        lambda c: list_apps(c),
        lambda c: start_app(c, "api"),
        lambda c: stop_app(c, "api"),
        lambda c: restart_app(c, "api"),
        lambda c: remove_app(c, "api"),
        lambda c: get_app_logs(c, "api"),
        lambda c: list(stream_app_logs(c, "api")),
    ],
)
def test_connect_error_becomes_backseat_error(monkeypatch, conn, call):
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=req)

    _install_mock_transport(monkeypatch, handler)

    with pytest.raises(BackseatError, match="Agent unreachable"):
        call(conn)


# ── LAN vs remote tunnel routing & remote_url sync ────────────────────────────


def test_remote_url_fallback_when_lan_unreachable(monkeypatch, conn):
    conn.remote_url = "https://tunnel.trycloudflare.com/"
    reqs = _install_mock_transport(
        monkeypatch, lambda req: httpx.Response(200, json=_health_payload())
    )

    snap = get_health(conn)

    assert isinstance(snap, HealthSnapshot)
    assert str(reqs[0].url) == "https://tunnel.trycloudflare.com/health"


def test_lan_reachable_syncs_new_remote_url_into_config(tmp_path, monkeypatch, conn):
    cfg_path = tmp_path / ".backseat" / "config.json"
    monkeypatch.setattr(config, "CONFIG_PATH", cfg_path)
    conn.remote_url = "https://old.trycloudflare.com"
    save_config(BackseatConfig(connections=[conn], default_connection=conn.name))

    monkeypatch.setattr(health, "_lan_reachable", lambda c, timeout=0.5: True)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/remote/status":
            return httpx.Response(
                200, json={"active": True, "url": "https://new.trycloudflare.com"}
            )
        if req.url.path == "/health":
            return httpx.Response(200, json=_health_payload())
        raise AssertionError(f"unexpected {req.url}")

    reqs = _install_mock_transport(monkeypatch, handler)

    get_health(conn)

    assert [r.url.path for r in reqs] == ["/remote/status", "/health"]
    assert conn.remote_url == "https://new.trycloudflare.com"
    reloaded = load_config()
    assert reloaded.connections[0].remote_url == "https://new.trycloudflare.com"


def test_lan_check_is_shared_between_calls_and_redone_after_a_failure(monkeypatch, conn):
    probes = []
    monkeypatch.setattr(health, "_lan_reachable", lambda c, timeout=0.5: probes.append(1) or True)
    up = True

    def handler(request):
        if not up:
            raise httpx.ConnectError("gone")
        return httpx.Response(200, json=[] if request.url.path == "/apps" else {"active": False})

    recorded = _install_mock_transport(monkeypatch, handler)
    list_apps(conn)
    list_apps(conn)
    assert len(probes) == 1
    assert [r.url.path for r in recorded] == ["/remote/status", "/apps", "/apps"]

    up = False
    with pytest.raises(BackseatError):
        list_apps(conn)
    up = True
    list_apps(conn)
    assert len(probes) == 2


def test_lan_check_expires(monkeypatch, conn):
    probes = []
    monkeypatch.setattr(health, "_lan_reachable", lambda c, timeout=0.5: bool(probes.append(1)))
    monkeypatch.setattr(health, "ROUTE_TTL", -1.0)
    _install_mock_transport(monkeypatch, lambda r: httpx.Response(200, json=[]))
    list_apps(conn)
    list_apps(conn)
    assert len(probes) == 2


def test_https_client_still_verifies_certificates():
    import ssl

    http = health._Http()
    ctx = http._client("https://x.trycloudflare.com")._transport._pool._ssl_context
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert http._client("https://x.trycloudflare.com") is http._client("https://y.trycloudflare.com")
    assert http._client("http://192.168.1.5:8080") is not http._client("https://x.trycloudflare.com")
