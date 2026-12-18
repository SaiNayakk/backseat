"""Pairing, session token persistence, and request authentication."""

import json
import os
import secrets
import threading
import time

import qrcode
from flask import jsonify, request

from . import config

PAIRING_TOKEN: str = secrets.token_hex(4).upper()  # 8 hex chars, 32-bit entropy
SESSION_TOKEN: str = secrets.token_urlsafe(32)
paired: bool = False
_paired_lock = threading.Lock()

# Rate limiting for /pair endpoint
_pair_attempts: int = 0
_pair_locked_until: float = 0.0


def show_pairing_info(ip: str, port: int, already_paired: bool) -> None:
    print("\n" + "=" * 52)
    print("  BACKSEAT AGENT")
    print("=" * 52)

    if already_paired:
        print("\n  Already paired from a previous run — no need to run")
        print("  backseat init again. Your laptop's saved session still works.")
        print(f"\n  IP Address   :  {ip}")
        print(f"  Port         :  {port}")
        print("=" * 52)
        print(f"  Dashboard    :  http://{ip}:{port}/dashboard  (public, read-only)")
        print("=" * 52 + "\n")
        return

    pairing_string = f"backseat://{ip}:{port}#{PAIRING_TOKEN}"

    qr = qrcode.QRCode(border=1)
    qr.add_data(pairing_string)
    qr.make(fit=True)
    qr.print_ascii(invert=True)

    print(f"\n  IP Address   :  {ip}")
    print(f"  Port         :  {port}")
    print(f"  Pair Code    :  {PAIRING_TOKEN}")
    print(f"  (Code expires after {config.MAX_PAIR_ATTEMPTS} failed attempts)")
    print(f"\n  On your laptop:")
    print(f"    backseat init")
    print(f"  Enter [  {PAIRING_TOKEN}  ] when prompted.")
    print("=" * 52)
    print(f"  Dashboard    :  http://{ip}:{port}/dashboard  (public, read-only)")
    print("=" * 52 + "\n")


def _load_persisted_token() -> None:
    """Restore session token + paired state from a previous run, if present."""
    global SESSION_TOKEN, paired
    if not config.TOKEN_FILE.exists():
        return
    try:
        data = json.loads(config.TOKEN_FILE.read_text(encoding="utf-8"))
        SESSION_TOKEN = data["session_token"]
        paired = True
        config.log.info("Restored saved pairing — no need to re-pair after this restart.")
    except (json.JSONDecodeError, KeyError, OSError):
        config.log.warning("Could not read saved token file, ignoring.")


def _save_token() -> None:
    """Write the token owner-only (0600), atomically, so a crash can't leave a half-written file."""
    config.TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.TOKEN_FILE.with_suffix(".tmp")
    if tmp.exists():
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"session_token": SESSION_TOKEN}, f)
    os.replace(tmp, config.TOKEN_FILE)


def require_auth():
    """Returns an error response tuple, or None if the request carries the session token."""
    if not paired:
        return jsonify({"detail": "Agent not yet paired. Run backseat init."}), 403
    token = request.headers.get("x-backseat-token", "")
    if not (token and secrets.compare_digest(token, SESSION_TOKEN)):
        return jsonify({"detail": "Invalid token."}), 401
    return None


def pair_client(pairing_token: str, ssh_user: str):
    """Validate pairing_token with lockout tracking and return a Flask response."""
    global paired, _pair_attempts, _pair_locked_until

    with _paired_lock:
        if paired:
            return jsonify({"detail": "Already paired."}), 409

        now = time.time()
        if now < _pair_locked_until:
            remaining = int(_pair_locked_until - now)
            return jsonify({"detail": f"Too many failed attempts. Try again in {remaining}s."}), 429

        if not secrets.compare_digest(pairing_token.upper().strip(), PAIRING_TOKEN):
            _pair_attempts += 1
            config.log.warning(f"Failed pairing attempt {_pair_attempts}/{config.MAX_PAIR_ATTEMPTS}")
            if _pair_attempts >= config.MAX_PAIR_ATTEMPTS:
                _pair_locked_until = now + config.PAIR_LOCKOUT_SECONDS
                _pair_attempts = 0
                return jsonify({"detail": f"Too many failed attempts. Locked for {config.PAIR_LOCKOUT_SECONDS}s."}), 429
            return jsonify(
                {"detail": f"Invalid pairing code. {config.MAX_PAIR_ATTEMPTS - _pair_attempts} attempts remaining."}
            ), 403

        _pair_attempts = 0
        paired = True

    _save_token()
    config.log.info(f"Paired successfully with user '{ssh_user}'")
    return jsonify({"session_token": SESSION_TOKEN, "message": "Paired successfully"})
