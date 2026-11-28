"""Flask app setup, Termux boot script installer, signal handling, and CLI entrypoint."""

import os
import signal
import sys
import threading

from flask import Flask

from . import auth, config, handlers, supervisor, tunnel

app = Flask(__name__)
handlers.register_routes(app)


def handle_shutdown(signum, frame):
    config.log.info("Shutting down — stopping tunnel if active. Managed apps keep running.")
    tunnel.stop_tunnel_process()
    sys.exit(0)


def _install_boot_script() -> None:
    """Write a Termux:Boot script so the agent auto-starts after a phone reboot.

    Requires the separate Termux:Boot app (F-Droid) to be installed — Termux
    itself has no boot hook, Termux:Boot provides one via a broadcast receiver.
    """
    config.BOOT_SCRIPT_PATH.parent.mkdir(parents=True, exist_ok=True)
    script = (
        "#!/data/data/com.termux/files/usr/bin/sh\n"
        "termux-wake-lock\n"
        "backseat-agent\n"
    )
    config.BOOT_SCRIPT_PATH.write_text(script, encoding="utf-8")
    os.chmod(config.BOOT_SCRIPT_PATH, 0o700)
    print(f"[backseat] Wrote boot script to {config.BOOT_SCRIPT_PATH}")
    print("[backseat] Install the 'Termux:Boot' app from F-Droid if you haven't —")
    print("[backseat] it's what actually triggers this script on reboot.")
    print("[backseat] Then open Termux:Boot once so Android grants it permission.")


def main() -> None:
    argv = sys.argv[1:]

    # Some terminals (notably Windows' default console codepage) can't encode
    # the block characters the QR code uses. Termux/Android is always UTF-8,
    # so this only matters when running the agent locally for testing.
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass

    if "--install-boot" in argv:
        _install_boot_script()
        return

    config.check_dependencies()
    config.AGENT_HOME.mkdir(parents=True, exist_ok=True)
    config.LOGS_DIR.mkdir(parents=True, exist_ok=True)

    if "--reset-pairing" in argv and config.TOKEN_FILE.exists():
        config.TOKEN_FILE.unlink()
        print("[backseat] Cleared saved pairing — a new pairing code will be required.")

    auth._load_persisted_token()
    supervisor._load_and_start_apps()

    port = int(os.getenv("BACKSEAT_PORT", "8080"))
    config.AGENT_PORT = port
    ip = config.get_local_ip()
    auth.show_pairing_info(ip, port, already_paired=auth.paired)
    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    threading.Thread(target=supervisor._watchdog_loop, daemon=True).start()
    if config.REMOTE_FLAG_FILE.exists():
        threading.Thread(target=tunnel.start_remote_tunnel, daemon=True).start()
    app.run(host="0.0.0.0", port=port, threaded=True)
