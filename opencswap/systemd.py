"""Systemd user service management for ``opencswap-auto.service``."""

from __future__ import annotations

import getpass
import shutil
import subprocess
from pathlib import Path

from opencswap.paths import get_systemd_unit_path

SERVICE_NAME = "opencswap-auto.service"


def unit_contents(exec_bin: str) -> str:
    return (
        "[Unit]\n"
        "Description=ocswap auto - switch OpenCode accounts when nearing rate limits\n"
        "After=network-online.target opencode-serve.service\n"
        "Wants=network-online.target\n"
        "StartLimitIntervalSec=0\n\n"
        "[Service]\n"
        "Type=exec\n"
        f"ExecStart={exec_bin} auto\n"
        "Restart=always\n"
        "RestartSec=30\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=15,
    )


def is_service_active() -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        proc = _systemctl("is-active", SERVICE_NAME, check=False)
        return proc.stdout.strip() == "active"
    except Exception:
        return False


def is_service_enabled() -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        proc = _systemctl("is-enabled", SERVICE_NAME, check=False)
        return proc.stdout.strip() == "enabled"
    except Exception:
        return False


def is_linger_enabled() -> bool:
    if not shutil.which("loginctl"):
        return False
    try:
        user = getpass.getuser()
        proc = subprocess.run(
            ["loginctl", "show-user", user, "-p", "Linger", "--value"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return proc.stdout.strip().lower() == "yes"
    except Exception:
        return False


def enable_linger() -> bool:
    """Enable systemd user lingering so the service runs across logouts/reboots."""
    if not shutil.which("loginctl"):
        return False
    try:
        user = getpass.getuser()
        proc = subprocess.run(
            ["loginctl", "enable-linger", user],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        return proc.returncode == 0
    except Exception:
        return False


def install_service(
    exec_bin: str | None = None,
    *,
    enable: bool = True,
    start: bool = True,
    linger: bool = True,
) -> Path:
    bin_path = exec_bin or shutil.which("ocswap") or str(Path.home() / ".local" / "bin" / "ocswap")
    unit_path = get_systemd_unit_path()
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(unit_contents(bin_path), encoding="utf-8")
    _systemctl("daemon-reload")
    if enable and start:
        _systemctl("enable", "--now", SERVICE_NAME)
        _systemctl("restart", SERVICE_NAME)
    elif enable:
        _systemctl("enable", SERVICE_NAME)
    elif start:
        _systemctl("start", SERVICE_NAME)
    if linger:
        enable_linger()
    return unit_path


def uninstall_service() -> None:
    unit_path = get_systemd_unit_path()
    _systemctl("disable", "--now", SERVICE_NAME, check=False)
    unit_path.unlink(missing_ok=True)
    _systemctl("daemon-reload", check=False)


def start_service() -> None:
    if not get_systemd_unit_path().exists():
        install_service(enable=True, start=True)
    else:
        _systemctl("start", SERVICE_NAME)


def stop_service() -> None:
    _systemctl("stop", SERVICE_NAME)


def restart_service() -> None:
    if not get_systemd_unit_path().exists():
        install_service(enable=True, start=True)
    else:
        _systemctl("restart", SERVICE_NAME)


def service_status_payload() -> dict:
    unit_path = get_systemd_unit_path()
    return {
        "service": SERVICE_NAME,
        "installed": unit_path.exists(),
        "unitPath": str(unit_path),
        "active": is_service_active(),
        "enabled": is_service_enabled(),
        "linger": is_linger_enabled(),
    }
