"""Configuration, paths, constants, and startup helpers for backseat-agent."""

import logging
import os
import re
import socket
import sys
import time
from pathlib import Path

# ── Logging ────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("backseat")
logging.getLogger("werkzeug").setLevel(logging.ERROR)

# ── Runtime & Network ──────────────────────────────────────────────────────────

START_TIME = time.time()
AGENT_PORT = 8080  # overwritten in main() from BACKSEAT_PORT

# ── Persisted agent state (survives agent restarts, lives on the phone) ────────

AGENT_HOME = Path.home() / ".backseat" / "agent"
LOGS_DIR = AGENT_HOME / "logs"
APPS_FILE = AGENT_HOME / "apps.json"
# pid + process start time of each running app, so an agent restart re-adopts
# exactly the right process instead of guessing (not meaningful across reboots).
RUNTIME_FILE = AGENT_HOME / "runtime.json"
SHELL_NAMES = {"sh", "bash", "zsh", "fish", "dash", "login", "sshd", "ssh", "sshd-session"}
TOKEN_FILE = AGENT_HOME / "token.json"
REMOTE_FLAG_FILE = AGENT_HOME / "remote_enabled"
BOOT_SCRIPT_PATH = Path.home() / ".termux" / "boot" / "start-backseat.sh"

APP_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
MAX_LOG_BYTES = 5 * 1024 * 1024

# ── Watchdog & Pairing Limits ──────────────────────────────────────────────────

WATCHDOG_INTERVAL = 3.0
STABLE_AFTER_SECONDS = 60
MAX_BACKOFF_SECONDS = 60

MAX_PAIR_ATTEMPTS = 5
PAIR_LOCKOUT_SECONDS = 60

VITALS_ORIGINS = [
    o.strip()
    for o in os.getenv("BACKSEAT_PUBLIC_ORIGINS", "https://saiworks.nncs.in").split(",")
    if o.strip()
]


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def check_dependencies() -> None:
    missing = []
    for pkg in ("flask", "psutil", "qrcode"):
        try:
            __import__(pkg)
        except ImportError:
            missing.append(pkg)
    if missing:
        print(f"[backseat] Missing packages: {', '.join(missing)}")
        print(f"[backseat] Run: pip install {' '.join(missing)}")
        sys.exit(1)
