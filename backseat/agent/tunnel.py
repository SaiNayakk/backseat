"""Cloudflare quick-tunnel, named-tunnel discovery, and remote self-tunnel management."""

import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from . import config, supervisor

# Cloudflare tunnel state
_tunnel_process: Optional[subprocess.Popen] = None
_tunnel_url: Optional[str] = None
_tunnel_port: Optional[int] = None
_tunnel_lock = threading.Lock()

# Remote-access tunnel state — a dedicated quick tunnel exposing the agent's own
# port, separate from _tunnel_process above (which exposes one app port at a
# time). Lets `backseat` reach this agent over the internet, not just LAN.
_remote_process: Optional[subprocess.Popen] = None
_remote_url: Optional[str] = None
_remote_lock = threading.Lock()


def stop_tunnel_process() -> None:
    global _tunnel_process, _tunnel_url, _tunnel_port
    with _tunnel_lock:
        if _tunnel_process and _tunnel_process.poll() is None:
            _tunnel_process.terminate()
            try:
                _tunnel_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _tunnel_process.kill()
        _tunnel_process = None
        _tunnel_url = None
        _tunnel_port = None


def _read_tunnel_url(proc: subprocess.Popen) -> None:
    global _tunnel_url
    if proc.stderr is None:
        return
    for line in proc.stderr:
        if not _tunnel_url:
            match = re.search(r"https://[a-z0-9\-]+\.trycloudflare\.com", line)
            if match:
                with _tunnel_lock:
                    _tunnel_url = match.group(0)
                config.log.info(f"Tunnel URL: {_tunnel_url}")


def _check_port_live(port: int) -> bool:
    try:
        with socket.create_connection(("localhost", port), timeout=0.3):
            return True
    except OSError:
        return False


def _parse_ingress(text: str) -> list[tuple[str, Optional[int]]]:
    """Pair each `- hostname: ...` line with the `service: http://localhost:PORT`
    line that follows it in a cloudflared config.yml ingress block."""
    entries: list[tuple[str, Optional[int]]] = []
    current_host: Optional[str] = None
    for line in text.splitlines():
        host_match = re.match(r"\s*-\s*hostname:\s*(\S+)", line)
        if host_match:
            current_host = host_match.group(1)
            continue
        service_match = re.match(r"\s*service:\s*https?://localhost:(\d+)", line)
        if current_host:
            entries.append((current_host, int(service_match.group(1)) if service_match else None))
            current_host = None
    return entries


def _find_named_tunnel() -> Optional[list[dict]]:
    """Look for a managed app running `cloudflared ... tunnel run` with a local
    config.yml, distinct from the quick tunnel tracked by /tunnel/start above.
    Returns each ingress route (hostname, port, whether the local port is live),
    or None if no such app is alive."""
    with supervisor._apps_lock:
        for app in supervisor._apps.values():
            command = app.get("command", "")
            if "cloudflared" not in command or not re.search(r"\btunnel\b.*\brun\b", command):
                continue
            if not supervisor._is_app_alive(app):
                continue
            match = re.search(r"--config\s+(\S+)", command)
            if not match:
                return []
            try:
                text = Path(match.group(1)).read_text(encoding="utf-8")
            except OSError:
                return []
            return [
                {"hostname": host, "port": port, "live": port is not None and _check_port_live(port)}
                for host, port in _parse_ingress(text)
            ]
    return None


def start_quick_tunnel(port: int) -> tuple[Optional[dict], Optional[tuple[str, int]]]:
    """Start a quick tunnel for `port`. Returns (status_dict, None) or (None, (error_detail, status_code))."""
    global _tunnel_process, _tunnel_url, _tunnel_port

    stop_tunnel_process()

    with _tunnel_lock:
        _tunnel_url = None
        _tunnel_port = port

    try:
        proc = subprocess.Popen(
            ["cloudflared", "tunnel", "--config", "/dev/null", "--url", f"http://127.0.0.1:{port}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError:
        return None, ("cloudflared not found. Install with: pkg install cloudflared", 500)
    except (OSError, PermissionError) as e:
        return None, (f"Failed to start cloudflared: {e}", 500)

    with _tunnel_lock:
        _tunnel_process = proc

    thread = threading.Thread(target=_read_tunnel_url, args=(proc,), daemon=True)
    thread.start()

    # Wait up to 10s for URL, bail early if process dies
    for _ in range(20):
        with _tunnel_lock:
            if _tunnel_url:
                break
        if proc.poll() is not None:
            return None, (f"cloudflared exited unexpectedly (code {proc.returncode}). Check your network.", 500)
        time.sleep(0.5)

    with _tunnel_lock:
        active = _tunnel_process is not None and _tunnel_process.poll() is None
        return {"active": active, "url": _tunnel_url, "port": _tunnel_port}, None


def get_quick_tunnel_status() -> Optional[dict]:
    with _tunnel_lock:
        active = _tunnel_process is not None and _tunnel_process.poll() is None
        if active:
            return {
                "active": True,
                "url": _tunnel_url,
                "port": _tunnel_port,
                "mode": "quick",
                "routes": None,
            }
    return None


def stop_remote_process() -> None:
    global _remote_process, _remote_url
    with _remote_lock:
        if _remote_process and _remote_process.poll() is None:
            _remote_process.terminate()
            try:
                _remote_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _remote_process.kill()
        _remote_process = None
        _remote_url = None
    try:
        subprocess.run(["pkill", "-9", "-f", f"cloudflared tunnel.*:{config.AGENT_PORT}"], stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _read_remote_url(proc: subprocess.Popen) -> None:
    global _remote_url
    if proc.stderr is None:
        return
    for line in proc.stderr:
        if not _remote_url:
            match = re.search(r"https://[a-z0-9\-]+\.trycloudflare\.com", line)
            if match:
                with _remote_lock:
                    _remote_url = match.group(0)
                config.log.info(f"Remote access URL: {_remote_url}")


def start_remote_tunnel() -> tuple[bool, Optional[str]]:
    """Start (or restart) the quick tunnel exposing this agent's own port.
    Returns (started_ok, error_detail_if_not_ok)."""
    global _remote_process
    stop_remote_process()
    try:
        proc = subprocess.Popen(
            ["cloudflared", "tunnel", "--config", "/dev/null", "--url", f"http://127.0.0.1:{config.AGENT_PORT}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError:
        return False, "cloudflared not found. Install with: pkg install cloudflared"
    except (OSError, PermissionError) as e:
        return False, f"Failed to start cloudflared: {e}"

    with _remote_lock:
        _remote_process = proc

    threading.Thread(target=_read_remote_url, args=(proc,), daemon=True).start()

    for _ in range(40):
        with _remote_lock:
            if _remote_url:
                break
        if proc.poll() is not None:
            return False, f"cloudflared exited unexpectedly (code {proc.returncode})"
        time.sleep(0.5)
    return True, None


def get_remote_status_data() -> dict:
    with _remote_lock:
        active = _remote_process is not None and _remote_process.poll() is None
        return {"active": active, "url": _remote_url if active else None}


def get_remote_enable_data() -> dict:
    with _remote_lock:
        active = _remote_process is not None and _remote_process.poll() is None
        return {"active": active, "url": _remote_url}
