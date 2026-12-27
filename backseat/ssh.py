"""
SSH + SCP layer using paramiko.
Pure logic — no I/O, no prompts. All credentials passed in.
"""

import os
import queue
import socket
import threading
from pathlib import Path
from typing import Optional

try:
    import paramiko
except ImportError:
    raise ImportError(
        "SSH deploy requires paramiko. "
        "Install it with: pip install \"backseat[deploy]\""
    ) from None

from backseat.config import PhoneConnection, BackseatError

# OpenSSH allows 10 sessions per connection by default (MaxSessions).
UPLOAD_CHANNELS = 8


class SSHClient:
    def __init__(self, connection: PhoneConnection, password: Optional[str] = None):
        self.connection = connection
        self.password = password
        self._client: Optional[paramiko.SSHClient] = None

    def connect(self) -> None:
        client = paramiko.SSHClient()
        # AutoAddPolicy trusts any host key on first connect (TOFU — Trust On First Use).
        # This means a MITM on first connection would go undetected.
        # Acceptable for a personal LAN tool; use known_hosts verification for higher security.
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        kwargs = dict(
            hostname=self.connection.ip,
            port=self.connection.ssh_port,
            username=self.connection.user,
            timeout=15,
        )

        if self.connection.auth_method == "key":
            if not self.connection.key_path:
                raise BackseatError(
                    "Auth method is 'key' but no key_path is set. "
                    "Re-run [bold]backseat init[/bold]."
                )
            kwargs["key_filename"] = self.connection.key_path
        else:
            if not self.password:
                raise BackseatError(
                    "Password required but not provided."
                )
            kwargs["password"] = self.password

        try:
            client.connect(**kwargs)
        except paramiko.AuthenticationException:
            raise BackseatError("SSH authentication failed. Check your credentials.")
        except paramiko.ssh_exception.NoValidConnectionsError:
            raise BackseatError(
                f"Cannot connect to {self.connection.ip}:{self.connection.ssh_port}. "
                "Is the phone on the same network and is sshd running?\n"
                "  Start sshd in Termux: [bold]sshd[/bold]"
            )
        except (TimeoutError, socket.timeout):
            raise BackseatError(
                f"Connection timed out to {self.connection.ip}:{self.connection.ssh_port}."
            )
        except (paramiko.SSHException, socket.error, OSError) as e:
            raise BackseatError(f"SSH connection failed: {e}")

        # keep the session alive
        transport = client.get_transport()
        if transport:
            transport.set_keepalive(30)

        self._client = client

    def run(self, command: str) -> tuple[str, str, int]:
        """Run a command. Returns (stdout, stderr, returncode)."""
        if not self._client:
            raise BackseatError("SSH not connected.")
        _, stdout, stderr = self._client.exec_command(command)
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        code = stdout.channel.recv_exit_status()
        return out, err, code

    def run_background(self, command: str) -> None:
        """Run a command detached (nohup). Fire and forget."""
        self.run(f"nohup {command} > /dev/null 2>&1 &")

    def upload(self, local: Path, remote: str) -> list[str]:
        """
        Upload a file or directory over SFTP.
        Returns list of uploaded remote paths.
        """
        if not self._client:
            raise BackseatError("SSH not connected.")

        sftp = self._client.open_sftp()
        uploaded: list[str] = []

        try:
            resolved_remote = _resolve_remote_path(sftp, remote, local)
            if local.is_file():
                _ensure_remote_dir(sftp, os.path.dirname(resolved_remote))
                sftp.put(str(local), resolved_remote)
                uploaded.append(resolved_remote)
            elif local.is_dir():
                uploaded.extend(_upload_dir(self._client, sftp, local, resolved_remote))
            else:
                raise BackseatError(f"Local path not found: {local}")
        finally:
            sftp.close()

        return uploaded

    def close(self) -> None:
        if self._client:
            self._client.close()
            self._client = None

    def __enter__(self) -> "SSHClient":
        self.connect()
        return self

    def __exit__(self, *_) -> None:
        self.close()


# ── SFTP helpers ───────────────────────────────────────────────────────────────

def _resolve_remote_path(sftp: paramiko.SFTPClient, remote: str, local: Path) -> str:
    """Resolve ~, ~/, and directory targets to full remote paths."""
    if remote == "~" or remote == "~/":
        remote = sftp.normalize(".")
    elif remote.startswith("~/"):
        home = sftp.normalize(".")
        remote = f"{home}/{remote[2:]}"

    if local.is_file():
        is_dir = remote.endswith("/")
        if not is_dir:
            try:
                import stat
                is_dir = stat.S_ISDIR(sftp.stat(remote).st_mode)
            except (IOError, OSError):
                is_dir = False
        if is_dir:
            remote = f"{remote.rstrip('/')}/{local.name}"

    return remote


def _ensure_remote_dir(sftp: paramiko.SFTPClient, remote_dir: str) -> None:
    """Create remote directory tree if it doesn't exist."""
    if not remote_dir or remote_dir == "/":
        return
    path = remote_dir.replace("\\", "/")
    # Keep relative paths relative (to the SFTP working directory); only an absolute path starts at "/".
    current = "/" if path.startswith("/") else ""
    for part in path.split("/"):
        if not part:
            continue
        current = f"{current.rstrip('/')}/{part}" if current else part
        try:
            sftp.stat(current)
        except (IOError, OSError):
            try:
                sftp.mkdir(current)
            except (IOError, OSError):
                pass


def _upload_dir(client: paramiko.SSHClient, sftp: paramiko.SFTPClient, local_dir: Path, remote_dir: str) -> list[str]:
    """Recursively upload a directory. Returns list of uploaded remote paths."""
    _ensure_remote_dir(sftp, remote_dir)

    files: list[tuple[Path, str]] = []
    pending = [(local_dir, remote_dir)]
    while pending:
        local, remote = pending.pop()
        for item in local.iterdir():
            remote_path = f"{remote}/{item.name}"
            if item.is_file():
                files.append((item, remote_path))
            elif item.is_dir():
                # The parent exists by now, so this is the only level that can be missing.
                try:
                    sftp.mkdir(remote_path)
                except (IOError, OSError):
                    pass  # already there; if not, the uploads into it fail with a clear error
                pending.append((item, remote_path))

    _put_files(client, sftp, files)
    return [remote for _, remote in files]


def _put_files(client: paramiko.SSHClient, sftp: paramiko.SFTPClient, files: list[tuple[Path, str]]) -> None:
    """Upload files over several SFTP channels of the one connection.

    Each file costs a few network round trips whatever its size, so one at a time a folder of
    small files spends nearly all its time waiting. The first error stops the rest and is raised."""
    todo = queue.SimpleQueue()
    for f in files:
        todo.put(f)
    errors: list[BaseException] = []
    stop = threading.Event()

    def drain(channel: paramiko.SFTPClient) -> None:
        try:
            while not stop.is_set():
                local, remote = todo.get_nowait()
                channel.put(str(local), remote)
        except queue.Empty:
            pass
        except BaseException as e:
            errors.append(e)
            stop.set()

    def extra_channel() -> None:
        try:
            channel = client.open_sftp()
        except Exception:
            return  # the server allows fewer sessions; the other channels take the work
        try:
            drain(channel)
        finally:
            channel.close()

    threads = [
        threading.Thread(target=extra_channel, daemon=True) for _ in range(min(UPLOAD_CHANNELS, len(files)) - 1)
    ]
    for t in threads:
        t.start()
    try:
        drain(sftp)
        for t in threads:
            t.join()
    finally:
        stop.set()
    if errors:
        raise errors[0]
