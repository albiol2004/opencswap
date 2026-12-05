"""Filesystem paths for opencswap and OpenCode."""

from __future__ import annotations

import os
from pathlib import Path


def get_data_dir() -> Path:
    """Return the opencswap data/state directory (~/.local/share/opencswap)."""
    override = os.environ.get("OPENCSWAP_HOME")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "opencswap"


def get_opencode_data_dir() -> Path:
    """Return OpenCode's data directory (~/.local/share/opencode)."""
    override = os.environ.get("OPENCODE_DATA_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "opencode"


def get_opencode_config_dir() -> Path:
    """Return OpenCode's config directory (~/.config/opencode)."""
    override = os.environ.get("OPENCODE_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "opencode"


def get_opencode_db_path() -> Path:
    """Return OpenCode's SQLite database path."""
    return get_opencode_data_dir() / "opencode.db"


def get_opencode_service_json_path() -> Path:
    """Return OpenCode's service.json path (local API host/port/password)."""
    return get_opencode_config_dir() / "service.json"


def get_widget_cache_path() -> Path:
    """Return the XMacTahoe widget cache path (~/.cache/xmactahoe/opencode-usage.json)."""
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache).expanduser() if xdg_cache else Path.home() / ".cache"
    return base / "xmactahoe" / "opencode-usage.json"


def get_systemd_unit_path() -> Path:
    """Return user systemd unit path for opencswap-auto.service."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "systemd" / "user" / "opencswap-auto.service"
