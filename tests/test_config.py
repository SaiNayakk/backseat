import json
import stat
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from backseat import config
from backseat.config import (
    BackseatConfig,
    BackseatError,
    PhoneConnection,
    SavedCommand,
    get_command,
    get_connection,
    load_config,
    save_config,
)


@pytest.fixture
def tmp_config_path(tmp_path, monkeypatch):
    cfg_path = tmp_path / ".backseat" / "config.json"
    monkeypatch.setattr(config, "CONFIG_PATH", cfg_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return cfg_path


def _sample_connection(name: str = "phone", **overrides) -> PhoneConnection:
    data = {
        "name": name,
        "ip": "192.168.1.42",
        "port": 8080,
        "ssh_port": 8022,
        "user": "u0_a123",
        "auth_method": "key",
        "key_path": "~/.ssh/id_ed25519",
        "agent_token": "tok-abc",
        "remote_url": "https://example.trycloudflare.com",
    }
    data.update(overrides)
    return PhoneConnection(**data)


def test_load_missing_creates_default_config(tmp_config_path):
    assert not tmp_config_path.exists()

    loaded = load_config()

    assert loaded == BackseatConfig()
    assert tmp_config_path.exists()
    assert json.loads(tmp_config_path.read_text(encoding="utf-8")) == {
        "connections": [],
        "commands": [],
        "default_connection": None,
    }
    assert not tmp_config_path.with_suffix(".tmp").exists()


def test_save_and_load_round_trip(tmp_config_path):
    conn = _sample_connection()
    cmd = SavedCommand(name="logs", command="tail -n 50 app.log", description="Tail app logs")
    original = BackseatConfig(
        connections=[conn],
        commands=[cmd],
        default_connection="phone",
    )

    save_config(original)
    loaded = load_config()

    assert loaded == original
    assert loaded.connections[0].key_path == str((Path.home() / ".ssh" / "id_ed25519").resolve())
    assert not tmp_config_path.with_suffix(".tmp").exists()


def test_atomic_write_leaves_no_tmp_and_overwrites_existing(tmp_config_path):
    first = BackseatConfig(
        connections=[_sample_connection("first", ip="10.0.0.1", auth_method="password", key_path=None)],
        commands=[SavedCommand(name="hello", command="echo one")],
        default_connection="first",
    )
    save_config(first)
    assert tmp_config_path.exists()
    assert not tmp_config_path.with_suffix(".tmp").exists()

    second = BackseatConfig(
        connections=[_sample_connection("second", ip="10.0.0.2", auth_method="password", key_path=None)],
        commands=[SavedCommand(name="bye", command="echo two")],
        default_connection="second",
    )
    save_config(second)

    assert tmp_config_path.exists()
    assert not tmp_config_path.with_suffix(".tmp").exists()
    assert list(tmp_config_path.parent.iterdir()) == [tmp_config_path]

    loaded = load_config()
    assert loaded == second
    assert [c.name for c in loaded.connections] == ["second"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file permissions do not apply on Windows")
def test_save_sets_owner_only_permissions_on_posix(tmp_config_path):
    save_config(BackseatConfig())
    mode = stat.S_IMODE(tmp_config_path.stat().st_mode)
    assert mode == (stat.S_IRUSR | stat.S_IWUSR)


def test_load_corrupt_json_raises_json_decode_error(tmp_config_path):
    tmp_config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_config_path.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(json.JSONDecodeError):
        load_config()


def test_load_invalid_schema_raises_validation_error(tmp_config_path):
    tmp_config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_config_path.write_text(
        json.dumps(
            {
                "connections": [
                    {
                        "name": "bad",
                        "ip": "not-an-ip",
                        "user": "u0_a1",
                        "auth_method": "password",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValidationError):
        load_config()


def test_phone_connection_validators(tmp_config_path):
    conn_v6 = _sample_connection("v6", ip="::1", auth_method="password", key_path=None)
    assert conn_v6.ip == "::1"

    with pytest.raises(ValidationError):
        _sample_connection(ip="999.999.999.999")

    with pytest.raises(ValidationError):
        _sample_connection(auth_method="oauth")

    with pytest.raises(ValidationError):
        _sample_connection(port=0)

    with pytest.raises(ValidationError):
        _sample_connection(ssh_port=70000)


def test_get_connection_resolution(tmp_config_path):
    with pytest.raises(BackseatError, match="No phone connected"):
        get_connection(None, BackseatConfig())

    c1 = _sample_connection("first", ip="192.168.1.10", auth_method="password", key_path=None)
    c2 = _sample_connection("second", ip="192.168.1.11", auth_method="password", key_path=None)

    cfg_no_default = BackseatConfig(connections=[c1, c2], default_connection=None)
    assert get_connection(None, cfg_no_default) == c1
    assert get_connection("second", cfg_no_default) == c2

    cfg_with_default = BackseatConfig(connections=[c1, c2], default_connection="second")
    assert get_connection(None, cfg_with_default) == c2
    assert get_connection("first", cfg_with_default) == c1

    with pytest.raises(BackseatError, match="No connection named 'missing'"):
        get_connection("missing", cfg_with_default)

    save_config(cfg_with_default)
    assert get_connection(None) == c2


def test_get_command_resolution(tmp_config_path):
    cmd = SavedCommand(name="restart", command="pkill -f app")
    cfg = BackseatConfig(commands=[cmd])

    assert get_command("restart", cfg) == cmd

    with pytest.raises(BackseatError, match="No saved command 'unknown'"):
        get_command("unknown", cfg)

    save_config(cfg)
    assert get_command("restart") == cmd
