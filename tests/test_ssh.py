import socket
import stat
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

try:
    import paramiko
except ImportError:
    paramiko = types.ModuleType("paramiko")

    class _SSHException(Exception):
        pass

    class _AuthenticationException(_SSHException):
        pass

    class _NoValidConnectionsError(_SSHException):
        def __init__(self, errors=None):
            super().__init__("no valid connections")
            self.errors = errors or {}

    class _AutoAddPolicy:
        pass

    class _StubSSHClient:
        def set_missing_host_key_policy(self, policy) -> None:
            pass

    class _StubSFTPClient:
        pass

    ssh_exc_mod = types.ModuleType("paramiko.ssh_exception")
    ssh_exc_mod.NoValidConnectionsError = _NoValidConnectionsError
    paramiko.SSHException = _SSHException
    paramiko.AuthenticationException = _AuthenticationException
    paramiko.AutoAddPolicy = _AutoAddPolicy
    paramiko.SSHClient = _StubSSHClient
    paramiko.SFTPClient = _StubSFTPClient
    paramiko.ssh_exception = ssh_exc_mod
    sys.modules["paramiko"] = paramiko
    sys.modules["paramiko.ssh_exception"] = ssh_exc_mod

from backseat import ssh as ssh_mod
from backseat.config import BackseatError, PhoneConnection
from backseat.ssh import SSHClient


class FakeStream:
    def __init__(self, data: bytes, exit_code: int = 0):
        self._data = data
        self.channel = SimpleNamespace(recv_exit_status=lambda: exit_code)

    def read(self) -> bytes:
        return self._data


class FakeSFTP:
    def __init__(self, home: str = "/data/data/com.termux/files/home"):
        self.home = home
        self.dirs: set[str] = {"/", "/data", "/data/data", "/data/data/com.termux", "/data/data/com.termux/files", home}
        self.files: dict[str, bytes] = {}
        self.mkdir_calls: list[str] = []
        self.put_calls: list[tuple[str, str]] = []
        self.closed = False

    def normalize(self, path: str) -> str:
        if path == ".":
            return self.home
        return path

    def stat(self, path: str):
        if path in self.dirs:
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755)
        if path in self.files:
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o644)
        raise FileNotFoundError(path)

    def mkdir(self, path: str) -> None:
        if path in self.dirs:
            raise OSError(f"already exists: {path}")
        self.dirs.add(path)
        self.mkdir_calls.append(path)

    def put(self, local_path: str, remote_path: str) -> None:
        parent = remote_path.rsplit("/", 1)[0] or "/"
        assert parent in self.dirs, f"remote parent directory missing before put: {parent}"
        self.files[remote_path] = Path(local_path).read_bytes()
        self.put_calls.append((local_path, remote_path))

    def close(self) -> None:
        self.closed = True


class FakeParamikoClient:
    def __init__(self, sftp: FakeSFTP | None = None, exec_results=None, connect_error=None):
        self.sftp = sftp or FakeSFTP()
        self.exec_results = exec_results or {}
        self.connect_error = connect_error
        self.policy = None
        self.connect_kwargs = None
        self.keepalive = None
        self.executed: list[str] = []
        self.closed = False

    def set_missing_host_key_policy(self, policy) -> None:
        self.policy = policy

    def connect(self, **kwargs) -> None:
        self.connect_kwargs = kwargs
        if self.connect_error is not None:
            raise self.connect_error

    def get_transport(self):
        client = self

        class _Transport:
            def set_keepalive(self, interval: int) -> None:
                client.keepalive = interval

        return _Transport()

    def exec_command(self, command: str):
        self.executed.append(command)
        out, err, code = self.exec_results.get(command, (b"", b"", 0))
        return None, FakeStream(out, code), FakeStream(err, code)

    def open_sftp(self) -> FakeSFTP:
        return self.sftp

    def close(self) -> None:
        self.closed = True


def _conn(auth_method: str = "key", key_path: str | None = "/tmp/id_ed25519") -> PhoneConnection:
    return PhoneConnection(
        name="phone",
        ip="192.168.1.25",
        port=8080,
        ssh_port=8022,
        user="u0_a42",
        auth_method=auth_method,
        key_path=key_path,
    )


def test_connect_key_auth_and_context_manager(monkeypatch):
    fake = FakeParamikoClient()
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: fake)

    conn = _conn(auth_method="key", key_path="/tmp/test_key")
    with SSHClient(conn) as client:
        assert isinstance(fake.policy, paramiko.AutoAddPolicy)
        assert fake.connect_kwargs == {
            "hostname": "192.168.1.25",
            "port": 8022,
            "username": "u0_a42",
            "timeout": 15,
            "key_filename": conn.key_path,
        }
        assert fake.keepalive == 30
        assert client._client is fake

    assert fake.closed is True
    assert client._client is None


def test_connect_password_auth(monkeypatch):
    fake = FakeParamikoClient()
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: fake)

    conn = _conn(auth_method="password", key_path=None)
    client = SSHClient(conn, password="pw")
    client.connect()

    assert fake.connect_kwargs["password"] == "pw"
    assert "key_filename" not in fake.connect_kwargs


def test_connect_missing_credentials_raises_backseat_error(monkeypatch):
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", FakeParamikoClient)
    with pytest.raises(BackseatError, match="no key_path"):
        SSHClient(_conn(auth_method="key", key_path=None)).connect()

    with pytest.raises(BackseatError, match="Password required"):
        SSHClient(_conn(auth_method="password", key_path=None)).connect()


@pytest.mark.parametrize(
    "exc,match",
    [
        (paramiko.AuthenticationException("bad auth"), "authentication failed"),
        (paramiko.ssh_exception.NoValidConnectionsError({("127.0.0.1", 8022): OSError()}), "Cannot connect"),
        (socket.timeout("timed out"), "timed out"),
        (paramiko.SSHException("handshake failed"), "SSH connection failed"),
    ],
)
def test_connect_error_mapping(monkeypatch, exc, match):
    fake = FakeParamikoClient(connect_error=exc)
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: fake)

    with pytest.raises(BackseatError, match=match):
        SSHClient(_conn(auth_method="password", key_path=None), password="pw").connect()


def test_run_returns_output_and_exit_code(monkeypatch):
    fake = FakeParamikoClient(
        exec_results={
            "uname -a": (b"Linux localhost\n", b"", 0),
            "bad-cmd": (b"partial\xff", b"err msg\n", 127),
        }
    )
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: fake)

    with SSHClient(_conn(auth_method="password", key_path=None), password="pw") as client:
        out, err, code = client.run("uname -a")
        assert (out, err, code) == ("Linux localhost\n", "", 0)

        out2, err2, code2 = client.run("bad-cmd")
        assert out2 == "partial\ufffd"
        assert err2 == "err msg\n"
        assert code2 == 127

        client.run_background("python app.py")
        assert fake.executed[-1] == "nohup python app.py > /dev/null 2>&1 &"


def test_run_and_upload_when_not_connected_raise_backseat_error(tmp_path):
    client = SSHClient(_conn(auth_method="password", key_path=None), password="pw")

    with pytest.raises(BackseatError, match="not connected"):
        client.run("ls")

    with pytest.raises(BackseatError, match="not connected"):
        client.upload(tmp_path, "~/dest")


def test_upload_single_file_expands_tilde_and_creates_parent(tmp_path, monkeypatch):
    sftp = FakeSFTP()
    fake = FakeParamikoClient(sftp=sftp)
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: fake)

    local_file = tmp_path / "script.py"
    local_file.write_bytes(b"print('hi')\n")

    with SSHClient(_conn(auth_method="password", key_path=None), password="pw") as client:
        uploaded = client.upload(local_file, "~/apps/demo/")

    expected = "/data/data/com.termux/files/home/apps/demo/script.py"
    assert uploaded == [expected]
    assert sftp.files[expected] == b"print('hi')\n"
    assert "/data/data/com.termux/files/home/apps" in sftp.dirs
    assert "/data/data/com.termux/files/home/apps/demo" in sftp.dirs
    assert sftp.closed is True


def test_upload_directory_walks_tree_creates_dirs_and_puts_every_file(tmp_path, monkeypatch):
    src = tmp_path / "myproj"
    (src / "sub" / "nested").mkdir(parents=True)
    (src / "app.py").write_bytes(b"app")
    (src / "sub" / "cfg.json").write_bytes(b"{}")
    (src / "sub" / "nested" / "data.txt").write_bytes(b"123")

    sftp = FakeSFTP()
    fake = FakeParamikoClient(sftp=sftp)
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: fake)

    with SSHClient(_conn(auth_method="password", key_path=None), password="pw") as client:
        uploaded = client.upload(src, "~/myproj")

    base = "/data/data/com.termux/files/home/myproj"
    expected_files = {
        f"{base}/app.py": b"app",
        f"{base}/sub/cfg.json": b"{}",
        f"{base}/sub/nested/data.txt": b"123",
    }
    assert set(uploaded) == set(expected_files)
    assert sftp.files == expected_files
    assert f"{base}" in sftp.dirs
    assert f"{base}/sub" in sftp.dirs
    assert f"{base}/sub/nested" in sftp.dirs
    assert sftp.closed is True


def test_upload_missing_local_path_raises_and_closes_sftp(tmp_path, monkeypatch):
    sftp = FakeSFTP()
    fake = FakeParamikoClient(sftp=sftp)
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: fake)

    with SSHClient(_conn(auth_method="password", key_path=None), password="pw") as client:
        with pytest.raises(BackseatError, match="Local path not found"):
            client.upload(tmp_path / "does_not_exist", "~/target")

    assert sftp.closed is True


def test_upload_relative_remote_dir_creates_relative_dir(tmp_path, monkeypatch):
    src = tmp_path / "rel"
    src.mkdir()
    (src / "a.txt").write_bytes(b"ok")

    sftp = FakeSFTP()
    fake = FakeParamikoClient(sftp=sftp)
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: fake)

    with SSHClient(_conn(auth_method="password", key_path=None), password="pw") as client:
        client.upload(src, "relapp")

    assert "relapp" in sftp.dirs
    assert "/relapp" not in sftp.dirs


def _many_files(tmp_path, n=40):
    src = tmp_path / "many"
    for i in range(n):
        f = src / f"d{i % 4}" / f"f{i}.txt"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(str(i))
    return src


def test_upload_uses_every_channel_and_sends_each_file_once(tmp_path, monkeypatch):
    src = _many_files(tmp_path)
    sftp = FakeSFTP()
    fake = FakeParamikoClient(sftp=sftp)
    opened = []
    monkeypatch.setattr(fake, "open_sftp", lambda: opened.append(1) or sftp)
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: fake)

    with SSHClient(_conn(auth_method="password", key_path=None), password="pw") as client:
        uploaded = client.upload(src, "/app")

    assert len(opened) == ssh_mod.UPLOAD_CHANNELS
    assert sorted(uploaded) == sorted(r for _, r in sftp.put_calls)
    assert len(set(uploaded)) == 40
    assert sftp.files["/app/d1/f5.txt"] == b"5"


def test_upload_survives_a_server_that_refuses_extra_channels(tmp_path, monkeypatch):
    src = _many_files(tmp_path)
    sftp = FakeSFTP()
    fake = FakeParamikoClient(sftp=sftp)
    opened = []

    def open_sftp():
        opened.append(1)
        if len(opened) > 1:
            raise ssh_mod.paramiko.SSHException("Channel closed.")
        return sftp

    monkeypatch.setattr(fake, "open_sftp", open_sftp)
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: fake)

    with SSHClient(_conn(auth_method="password", key_path=None), password="pw") as client:
        assert len(client.upload(src, "/app")) == 40
    assert len(sftp.files) == 40


def test_upload_raises_when_any_file_fails(tmp_path, monkeypatch):
    src = _many_files(tmp_path)
    sftp = FakeSFTP()
    real_put = sftp.put

    def put(local, remote):
        if remote.endswith("f17.txt"):
            raise OSError("disk full")
        real_put(local, remote)

    monkeypatch.setattr(sftp, "put", put)
    monkeypatch.setattr(ssh_mod.paramiko, "SSHClient", lambda: FakeParamikoClient(sftp=sftp))

    with SSHClient(_conn(auth_method="password", key_path=None), password="pw") as client:
        with pytest.raises(OSError, match="disk full"):
            client.upload(src, "/app")
