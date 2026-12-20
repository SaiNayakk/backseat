"""Memory guard: heavy apps start only with headroom, and are stopped when memory runs out.

Pins the fix for 2026-12-20, when a heavy app started on a phone with too little memory took the
whole phone down.
"""
import json
import sys
import time

import pytest

from backseat import agent
from backseat.agent import guard, supervisor

SLEEPER = f'"{sys.executable}" -c "import time; time.sleep(120)"'
HEALTHY = {"MemAvailable": 3_400_000, "SwapTotal": 4_000_000, "SwapFree": 3_000_000}  # 3320 MB, 25 %
TIGHT = {"MemAvailable": 2_000_000, "SwapTotal": 4_000_000, "SwapFree": 3_000_000}  # 1953 MB: no new starts
CRITICAL = {"MemAvailable": 900_000, "SwapTotal": 4_000_000, "SwapFree": 3_000_000}  # 878 MB: stop
SWAPPING = {"MemAvailable": 3_400_000, "SwapTotal": 4_000_000, "SwapFree": 400_000}  # 90 % swap: stop


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "AGENT_HOME", tmp_path)
    monkeypatch.setattr(agent, "APPS_FILE", tmp_path / "apps.json")
    monkeypatch.setattr(agent, "RUNTIME_FILE", tmp_path / "runtime.json")
    monkeypatch.setattr(agent, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(agent, "TOKEN_FILE", tmp_path / "token.json")
    monkeypatch.setattr(agent, "SESSION_TOKEN", "session-secret-token")
    monkeypatch.setattr(agent, "paired", True)
    monkeypatch.setattr(guard, "MEMINFO", tmp_path / "meminfo")
    monkeypatch.setattr(supervisor, "_next_guard_check", 0.0)
    set_memory(tmp_path, HEALTHY)
    agent._apps.clear()
    yield
    with agent._apps_lock:
        for a in list(agent._apps.values()):
            agent._stop_app_process(a)
    agent._apps.clear()


def set_memory(tmp_path, values):
    (tmp_path / "meminfo").write_text(
        "MemTotal:        7590900 kB\n" + "".join(f"{k}: {v} kB\n" for k, v in values.items())
    )


@pytest.fixture
def client():
    return agent.app.test_client()


H = {"x-backseat-token": "session-secret-token"}


def add_app(name, heavy, running=False):
    app = agent._new_app_entry(name, SLEEPER, None, heavy)
    app["desired_state"] = "running" if running else "stopped"
    agent._apps[name] = app
    if running:
        agent._spawn_app(app)
    agent._persist_apps()
    return app


def test_reads_available_memory_and_swap_from_meminfo():
    r = guard.read_memory()
    assert r["available_mb"] == 3_400_000 // 1024
    assert r["swap_percent"] == 25


def test_light_app_starts_even_when_memory_is_tight(client, tmp_path):
    set_memory(tmp_path, CRITICAL)
    add_app("site", heavy=False)
    r = client.post("/apps/site/start", headers=H)
    assert r.status_code == 200
    assert r.get_json()["status"] == "running"


def test_heavy_app_start_is_refused_without_headroom(client, tmp_path):
    set_memory(tmp_path, TIGHT)
    add_app("sprout", heavy=True)
    r = client.post("/apps/sprout/start", headers=H)
    assert r.status_code == 409
    body = r.get_json()
    assert body["app"] == "sprout"
    assert any("available memory" in reason for reason in body["reasons"])
    app = agent._apps["sprout"]
    assert app["desired_state"] == "stopped"
    assert app["pid"] is None


def test_heavy_app_start_is_refused_while_swapping(client, tmp_path):
    set_memory(tmp_path, SWAPPING)
    add_app("sprout", heavy=True)
    r = client.post("/apps/sprout/start", headers=H)
    assert r.status_code == 409
    assert any("swap" in reason for reason in r.get_json()["reasons"])


def test_heavy_app_starts_with_headroom(client):
    add_app("sprout", heavy=True)
    r = client.post("/apps/sprout/start", headers=H)
    assert r.status_code == 200
    assert r.get_json()["status"] == "running"


def test_create_heavy_app_is_refused_without_headroom(client, tmp_path):
    set_memory(tmp_path, TIGHT)
    r = client.post("/apps", headers=H, json={"name": "big", "command": SLEEPER, "heavy": True})
    assert r.status_code == 409
    assert "big" not in agent._apps


def test_guard_stops_heavy_apps_and_trips_when_memory_runs_out(tmp_path):
    heavy = add_app("sprout", heavy=True, running=True)
    light = add_app("site", heavy=False, running=True)
    set_memory(tmp_path, CRITICAL)

    agent._watchdog_tick()

    assert heavy["desired_state"] == "stopped" and heavy["pid"] is None
    assert light["status"] == "running" and agent._is_app_alive(light)
    trip = guard.tripped()
    assert trip["stopped"] == ["sprout"]
    assert any("available memory" in r for r in trip["reasons"])
    saved = {a["name"]: a for a in json.loads((tmp_path / "apps.json").read_text())}
    assert saved["sprout"]["desired_state"] == "stopped" and saved["sprout"]["heavy"] is True


def test_guard_does_nothing_while_memory_is_healthy():
    heavy = add_app("sprout", heavy=True, running=True)
    agent._watchdog_tick()
    assert heavy["status"] == "running"
    assert guard.tripped() is None


def test_trip_blocks_heavy_starts_until_cleared(client, tmp_path):
    add_app("sprout", heavy=True, running=True)
    set_memory(tmp_path, CRITICAL)
    agent._watchdog_tick()
    set_memory(tmp_path, HEALTHY)

    r = client.post("/apps/sprout/start", headers=H)
    assert r.status_code == 409
    assert "tripped" in r.get_json()["reasons"][0]

    r = client.post("/guard/clear", headers=H)
    assert r.status_code == 200 and r.get_json()["cleared"] is True
    assert client.post("/apps/sprout/start", headers=H).status_code == 200


def test_restart_of_running_heavy_app_is_refused_while_tripped(client, tmp_path):
    app = add_app("sprout", heavy=True, running=True)
    guard.trip(["test"], [])
    pid = app["pid"]
    r = client.post("/apps/sprout/restart", headers=H)
    assert r.status_code == 409
    assert app["pid"] == pid and agent._is_app_alive(app)  # the running copy is left alone


def test_heavy_apps_wait_for_the_boot_delay_then_start_if_memory_allows(tmp_path):
    (tmp_path / "apps.json").write_text(json.dumps([
        {"name": "sprout", "command": SLEEPER, "cwd": None, "desired_state": "running", "heavy": True},
        {"name": "site", "command": SLEEPER, "cwd": None, "desired_state": "running"},
    ]))
    agent._load_and_start_apps()
    sprout, site = agent._apps["sprout"], agent._apps["site"]
    assert site["status"] == "running"  # light apps start at once
    assert sprout["status"] == "waiting" and sprout["pid"] is None

    agent._watchdog_tick()  # still inside the boot delay
    assert sprout["pid"] is None

    sprout["boot_hold_until"] = time.time() - 1  # delay over
    agent._watchdog_tick()
    assert sprout["status"] == "running" and sprout["restart_count"] == 0


def test_boot_start_is_held_while_memory_is_tight(tmp_path):
    add_app("sprout", heavy=True)
    app = agent._apps["sprout"]
    app.update(desired_state="running", status="waiting", boot_hold_until=0.0)
    set_memory(tmp_path, TIGHT)

    agent._watchdog_tick()
    assert app["status"] == "held" and app["pid"] is None and app["held_reasons"]
    assert app["restart_count"] == 0

    set_memory(tmp_path, HEALTHY)
    app["next_restart_at"] = 0.0
    agent._watchdog_tick()
    assert app["status"] == "running"


def test_crash_restart_of_heavy_app_is_held_without_headroom(tmp_path):
    app = add_app("sprout", heavy=True, running=True)
    agent._stop_app_process(app)  # simulate a crash: desired running, process gone
    app["status"] = "running"
    set_memory(tmp_path, TIGHT)

    agent._watchdog_tick()
    assert app["status"] == "held" and app["pid"] is None
    assert app["next_restart_at"] > time.time()


def test_patch_marks_an_app_heavy_and_persists_it(client, tmp_path):
    add_app("t3", heavy=False)
    r = client.patch("/apps/t3", headers=H, json={"heavy": True})
    assert r.status_code == 200 and r.get_json()["heavy"] is True
    saved = json.loads((tmp_path / "apps.json").read_text())
    assert saved[0]["heavy"] is True


def test_light_apps_keep_their_saved_shape(tmp_path):
    add_app("site", heavy=False)
    saved = json.loads((tmp_path / "apps.json").read_text())
    assert "heavy" not in saved[0]


def test_guard_json_overrides_the_limits(client, tmp_path):
    (tmp_path / "guard.json").write_text(json.dumps({"start_min_available_mb": 1000, "bogus": 5}))
    set_memory(tmp_path, TIGHT)
    add_app("sprout", heavy=True)
    assert client.post("/apps/sprout/start", headers=H).status_code == 200
    status = client.get("/guard", headers=H).get_json()
    assert status["limits"]["start_min_available_mb"] == 1000 and "bogus" not in status["limits"]
    assert status["reading"]["available_mb"] == 2_000_000 // 1024


def test_guard_endpoints_need_auth(client):
    assert client.get("/guard").status_code == 401
    assert client.post("/guard/clear").status_code == 401
