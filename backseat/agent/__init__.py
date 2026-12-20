"""
Backseat Agent — runs on Android phone inside Termux

Install (in Termux):
    pkg install python openssh
    pip install "backseat[agent]"
    sshd
    backseat-agent

On startup shows a QR code + pairing code so you can pair
from your laptop with: backseat init
"""

import json
import logging
import os
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType

import psutil
import qrcode
from flask import Flask

from . import auth, config, dashboard, handlers, metrics, server, supervisor, tunnel

_EXPORT_MAP = {
    # config
    "log": config,
    "START_TIME": config,
    "AGENT_PORT": config,
    "AGENT_HOME": config,
    "LOGS_DIR": config,
    "APPS_FILE": config,
    "RUNTIME_FILE": config,
    "SHELL_NAMES": config,
    "TOKEN_FILE": config,
    "REMOTE_FLAG_FILE": config,
    "APP_NAME_RE": config,
    "MAX_LOG_BYTES": config,
    "WATCHDOG_INTERVAL": config,
    "STABLE_AFTER_SECONDS": config,
    "MAX_BACKOFF_SECONDS": config,
    "MAX_PAIR_ATTEMPTS": config,
    "PAIR_LOCKOUT_SECONDS": config,
    "VITALS_ORIGINS": config,
    "BOOT_SCRIPT_PATH": config,
    "get_local_ip": config,
    "check_dependencies": config,
    # auth
    "PAIRING_TOKEN": auth,
    "SESSION_TOKEN": auth,
    "paired": auth,
    "_paired_lock": auth,
    "_pair_attempts": auth,
    "_pair_locked_until": auth,
    "show_pairing_info": auth,
    "_load_persisted_token": auth,
    "_save_token": auth,
    "require_auth": auth,
    # supervisor
    "_apps": supervisor,
    "_apps_lock": supervisor,
    "_persist_apps": supervisor,
    "_load_apps_file": supervisor,
    "_new_app_entry": supervisor,
    "_rotate_log_if_needed": supervisor,
    "_shell_command": supervisor,
    "_save_runtime": supervisor,
    "_load_runtime": supervisor,
    "_create_time": supervisor,
    "_spawn_app": supervisor,
    "_proc_matches_app": supervisor,
    "_is_app_alive": supervisor,
    "_stop_app_process": supervisor,
    "_stop_group": supervisor,
    "_stop_tree": supervisor,
    "_app_public": supervisor,
    "_load_and_start_apps": supervisor,
    "_watchdog_loop": supervisor,
    "_watchdog_tick": supervisor,
    "_try_start": supervisor,
    "_guard_check": supervisor,
    # tunnel
    "_tunnel_process": tunnel,
    "_tunnel_url": tunnel,
    "_tunnel_port": tunnel,
    "_tunnel_lock": tunnel,
    "_remote_process": tunnel,
    "_remote_url": tunnel,
    "_remote_lock": tunnel,
    "stop_tunnel_process": tunnel,
    "_read_tunnel_url": tunnel,
    "_check_port_live": tunnel,
    "_parse_ingress": tunnel,
    "_find_named_tunnel": tunnel,
    "stop_remote_process": tunnel,
    "_read_remote_url": tunnel,
    "start_remote_tunnel": tunnel,
    # metrics
    "request_count": metrics,
    "_status_cache": metrics,
    "_vitals_cache": metrics,
    "_battery_cache": metrics,
    "_vitals_lock": metrics,
    "_get_cpu_percent": metrics,
    "_system_snapshot": metrics,
    "_battery": metrics,
    # dashboard
    "_HTML": dashboard,
    "_DASHBOARD_HTML": dashboard,
    # handlers
    "root": handlers,
    "ping": handlers,
    "pair": handlers,
    "health": handlers,
    "public_status": handlers,
    "_public_cors": handlers,
    "public_vitals": handlers,
    "run_command": handlers,
    "apps_list": handlers,
    "apps_create": handlers,
    "apps_start": handlers,
    "apps_stop": handlers,
    "apps_restart": handlers,
    "apps_remove": handlers,
    "apps_logs": handlers,
    "tunnel_status": handlers,
    "tunnel_start": handlers,
    "tunnel_stop": handlers,
    "remote_status": handlers,
    "remote_enable": handlers,
    "remote_disable": handlers,
    "dashboard": handlers,
    # server
    "app": server,
    "handle_shutdown": server,
    "_install_boot_script": server,
    "main": server,
}

__all__ = list(_EXPORT_MAP)


class _ModuleAlias:
    """Data descriptor forwarding attribute access to the owning submodule."""

    def __init__(self, module: ModuleType, name: str) -> None:
        self.module = module
        self.name = name

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self
        return getattr(self.module, self.name)

    def __set__(self, obj, value) -> None:
        setattr(self.module, self.name, value)

    def __delete__(self, obj) -> None:
        delattr(self.module, self.name)


class _AgentModule(ModuleType):
    """Module subclass exposing live submodule attributes via data descriptors."""

    def __dir__(self) -> list[str]:
        return sorted(set(super().__dir__()) | set(_EXPORT_MAP))


for _name, _mod in _EXPORT_MAP.items():
    setattr(_AgentModule, _name, _ModuleAlias(_mod, _name))

sys.modules[__name__].__class__ = _AgentModule
