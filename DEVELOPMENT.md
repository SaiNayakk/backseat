# Backseat — Developer Guide

## What is this?
A Python CLI tool that turns your Android phone (running Termux) into a personal deploy server
and 24/7 host: deploy apps, keep them running with auto-restart, run saved commands, monitor
health, and manage Cloudflare tunnels — all from your laptop terminal.

## Architecture

```
[Laptop — backseat CLI]  ──SSH/SCP──▶  [Android Phone / Termux]
          │                                       │
          │◀──── HTTP (health, run, apps, tunnel)─│
          │
  [Rich terminal dashboard]          [Web dashboard at :8080/dashboard]
```

### Two sides, one package:
1. **`backseat/`** — Python CLI (Typer + Rich), runs on your laptop
2. **`backseat/agent/`** — Flask HTTP server package, runs inside Termux on your phone

Both ship from the same `backseat` package and `pyproject.toml` — there is no separate top-level
`agent/` directory or FastAPI process; `backseat-agent` is a console-script entry point into
`backseat.agent:main` (defined in `backseat/agent/server.py`, with `backseat/agent/__init__.py`
re-exporting package symbols and `backseat/agent/__main__.py` supporting `python -m backseat.agent`).

### How they talk:
| Channel | Used for |
|---|---|
| HTTP (httpx → Flask) | Health stats, running commands, managed apps, tunnel & remote access |
| SSH/SCP (paramiko) | Deploying files, SSH fallback when agent is down |

### Auth flow:
1. `backseat-agent` — phone prints QR + 8-char pairing code
2. `backseat init` — laptop sends code to `/pair`, gets back a session token
3. All subsequent API calls use `x-backseat-token: <session_token>` header
4. SSH uses key or password (chosen at init, passwords never stored in config)
5. The agent persists its session token to `~/.backseat/agent/token.json` on the phone, so a
   restart of `backseat-agent` (crash, reboot, manual) doesn't force re-pairing. Use
   `backseat-agent --reset-pairing` to invalidate it deliberately.

### Managed apps (the 24/7 piece):
`backseat deploy <local> <remote> --start "<cmd>"` registers `<cmd>` as a named "app" on the agent
instead of firing a detached SSH `nohup` process. The agent then owns its lifecycle:
- Spawned via `subprocess.Popen(..., start_new_session=True)` (non-Windows) so it survives the
  agent process dying, not just a laptop disconnect.
- A watchdog thread (`_watchdog_loop` in `backseat/agent/supervisor.py`) polls liveness every 3s and restarts crashed
  apps, with exponential backoff capped at 60s between attempts.
- App registration (name, command, cwd, desired running/stopped state) is persisted to
  `~/.backseat/agent/apps.json` on the phone, so it survives an agent restart. On startup the
  agent first checks `~/.backseat/agent/runtime.json` (persisted pid and process start time) to
  re-adopt the exact running process, and falls back to matching cmdline/cwd against live
  processes (pids aren't meaningful across a phone reboot).
- stdout/stderr are captured to `~/.backseat/agent/logs/<name>.log` (rotated at 5MB, one backup
  kept), readable via `backseat apps logs <name>` (tail or `--follow` streaming).

`backseat-agent --install-boot` writes a Termux:Boot script (`~/.termux/boot/start-backseat.sh`)
so the agent — and therefore all managed apps — comes back after a phone reboot too. This needs
the separate Termux:Boot app from F-Droid; Termux itself has no boot hook.

## Project Structure
```
backseat/
├── .github/
│   └── workflows/
│       └── ci.yml      # GitHub Actions CI (compile, public endpoint smoke checks, pytest)
├── backseat/
│   ├── __init__.py
│   ├── __main__.py     # python -m backseat entry point
│   ├── cli.py          # all CLI commands (typer): deploy, run, apps, tunnel, remote, ...
│   ├── config.py       # pydantic models + laptop config file (~/.backseat/config.json)
│   ├── ssh.py          # SSH + SFTP upload via paramiko
│   ├── health.py       # HTTP client for agent API (health, apps, tunnel, remote)
│   ├── dashboard.py    # Rich live terminal dashboard
│   └── agent/          # Flask server package — runs ON the phone in Termux
│       ├── __init__.py     # re-exports submodule symbols for compatibility
│       ├── __main__.py     # python -m backseat.agent entry point
│       ├── config.py       # paths, constants, logging, check_dependencies()
│       ├── auth.py         # pairing, session token persistence, request auth
│       ├── supervisor.py   # managed app persistence, lifecycle, adoption, watchdog
│       ├── tunnel.py       # Cloudflare quick/named tunnels & remote self-tunnel
│       ├── metrics.py      # system metrics, Termux battery, public status/vitals caches
│       ├── dashboard.py    # web dashboard HTML template & security headers
│       ├── handlers.py     # Flask HTTP route handlers
│       └── server.py       # Flask app setup, Termux:Boot installer, signals, main()
├── npm/                # `npm install -g backseat` wrapper that shells out to pip
├── tests/              # pytest tests (characterization + supervisor tests)
├── DEVELOPMENT.md      # this file
├── README.md
├── LICENSE
├── pyproject.toml
├── requirements.txt
└── termux-setup.sh     # one-command Termux setup script
```

## Running Tests
```bash
pip install -e ".[agent,cli,deploy]" pytest
pytest -q
```

CI (`.github/workflows/ci.yml`) runs `python -m compileall -q backseat`, public endpoint smoke checks, and `python -m pytest -q tests` on pushes to `main` and pull requests.

## Benchmarks
```bash
git worktree add --detach ../backseat-old origin/main
python benchmarks/bench.py ../backseat-old . [startup client upload] [--seconds N]
```

Compares two checkouts by alternating between them, against a local stand-in for the phone with a
simulated 10 ms network round trip. On a busy machine trust the CPU column and the best times over
the wall-clock medians, and compare a checkout with itself to see how large the noise is.

## CLI Reference
```bash
backseat init                     # pair with phone (QR + 8-char code)
backseat status                   # live dashboard: CPU, RAM, uptime, apps, tunnel
backseat deploy <local> <remote>  # upload files via SCP
backseat deploy <local> <remote> --start "<cmd>"            # ...and register as a managed app
backseat deploy <local> <remote> --start "<cmd>" --foreground  # ...run once over SSH instead
backseat run <name>               # run a saved command (HTTP → SSH fallback)
backseat add <name>               # save a new command
backseat list                     # list all saved commands
backseat remove <name>            # delete a saved command
backseat connections              # list saved phone connections
backseat apps list                # list managed apps: status, pid, uptime, restarts
backseat apps logs <name> [-f]    # tail or follow an app's combined stdout/stderr
backseat apps start/stop/restart/remove <name>
backseat tunnel start <port>      # start Cloudflare quick tunnel on phone
backseat tunnel stop              # stop tunnel
backseat tunnel status            # show tunnel URL or named tunnel routes
backseat remote enable            # expose agent over Cloudflare quick tunnel for off-WiFi access
backseat remote status            # show remote access status and URL
backseat remote sync              # refresh saved remote URL after an agent restart
backseat remote disable           # stop remote access
```

## Agent API
| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | / | None | Redirect to `/dashboard` |
| GET | /ping | None | Reachability check (used before pairing) |
| POST | /pair | None | Exchange pairing code for session token |
| GET | /health | Token | CPU, RAM, storage, uptime, request count, processes |
| GET | /public/status | None | Public read-only status (metrics, app states, named tunnel hostnames, battery) |
| GET | /public/vitals | None | Public summary (`apps_up`, `apps_total`, CPU, uptime, battery) |
| POST | /run | Token | Run shell command, return stdout/stderr/code |
| GET | /apps | Token | List managed apps + runtime status |
| POST | /apps | Token | Register + start a managed app `{name, command, cwd}` |
| POST | /apps/\<name\>/start | Token | Start (clears crash-backoff state) |
| POST | /apps/\<name\>/stop | Token | Stop; watchdog won't auto-restart it |
| POST | /apps/\<name\>/restart | Token | Stop then start, resets restart_count |
| DELETE | /apps/\<name\> | Token | Stop, forget, delete its log file |
| GET | /apps/\<name\>/logs | Token | `?lines=N` tail, or `?follow=1` to stream (chunked) |
| GET | /tunnel/status | Token | Tunnel active state + URL or named routes |
| POST | /tunnel/start | Token | Start cloudflared quick tunnel |
| POST | /tunnel/stop | Token | Stop active tunnel |
| GET | /remote/status | Token | Remote self-tunnel active state + URL |
| POST | /remote/enable | Token | Enable persistent remote self-tunnel |
| POST | /remote/disable | Token | Disable remote self-tunnel |
| GET | /dashboard | None | Public read-only web dashboard HTML |

## Key Libraries
| Library | Side | Purpose |
|---|---|---|
| `typer` | laptop | CLI framework |
| `rich` | laptop | Terminal dashboard + formatting |
| `paramiko` | laptop | SSH + SCP |
| `httpx` | laptop | HTTP client for agent API (incl. streaming log follow) |
| `pydantic` | laptop | Models + config validation |
| `flask` | phone | HTTP server |
| `psutil` | phone | System metrics + liveness/adoption checks for managed apps |
| `qrcode` | phone | QR code on startup |

## Config
- `~/.backseat/config.json` (laptop) — connections and saved commands. `0600` on Unix, atomic
  writes (`.tmp` → rename).
- `~/.backseat/agent/` (phone) — `token.json` (persisted session token), `apps.json` (registered
  apps + desired state), `runtime.json` (pid + start time for re-adoption), `remote_enabled`
  (flag file to auto-start the remote self-tunnel), `logs/<name>.log` (per-app output).

## Phone Setup
```bash
# In Termux
pkg install python openssh cloudflared
pip install "backseat[agent]"
sshd                   # SSH server on port 8022
backseat-agent         # Backseat agent on port 8080

# Optional: survive phone reboots (needs the Termux:Boot app from F-Droid)
backseat-agent --install-boot
```

## Dev Notes
- `backseat run` tries HTTP first, falls back to SSH if agent is unreachable. `backseat deploy
  --start` (without `--foreground`) requires the agent — managed apps have no SSH fallback since
  they need the watchdog.
- Directory SCP walks the tree manually — paramiko has no `scp -r`
- Never use `typer.prompt()` or `input()` inside a `rich.live.Live` context — corrupts output
- Agent uses `threading.Lock`/`RLock` across submodules: `_tunnel_lock` and `_remote_lock` in
  `backseat/agent/tunnel.py`, `_apps_lock` in `backseat/agent/supervisor.py`, `_paired_lock` in
  `backseat/agent/auth.py`, and `_vitals_lock` in `backseat/agent/metrics.py`
- Rich Live dashboard polls health + tunnel + apps sequentially (2s interval)
- `check_dependencies()` in `backseat/agent/config.py` gives a clean error if packages are missing
- `backseat/cli.py` (stdout/stderr on import) and `backseat/agent/server.py` (stdout on startup in
  `main()`) reconfigure console streams to UTF-8 — Rich's checkmarks/bullets and the QR code
  otherwise crash on Windows' legacy console codepage (harmless on Termux, which is always UTF-8,
  but matters for local testing on Windows)
- App re-adoption after an agent restart first checks `runtime.json` (`pid` + process start time
  via `psutil` or `/proc/<pid>/stat`), then falls back to a cmdline/cwd match via `psutil`
  (skipping shells in `SHELL_NAMES`) — pids aren't stable across a phone reboot
