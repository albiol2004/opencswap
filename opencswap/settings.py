"""Tool settings persisted at ``<data_dir>/settings.json``."""

from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opencswap.exceptions import ConfigError
from opencswap.fsutil import atomic_write_json

SETTINGS_SCHEMA_VERSION = 1
SETTINGS_FILENAME = "settings.json"

_logger = logging.getLogger("opencswap")


@dataclass(frozen=True)
class AutoSwitchSettings:
    """Policy knobs for ``ocswap auto``."""

    threshold: float = 90.0
    interval_seconds: float = 60.0
    cooldown_seconds: float = 300.0
    hysteresis_pct: float = 10.0
    strategy: str = "best"  # "best" | "consume-first"
    include_api_key_accounts: bool = False
    unhealthy_ticks: int = 3


@dataclass(frozen=True)
class SettingSpec:
    """Metadata and validation constraints for one setting key."""

    section: str
    json_key: str
    field: str
    kind: str  # "float" | "int" | "bool" | "choice"
    lo: float | None = None
    hi: float | None = None
    choices: tuple[str, ...] = ()
    help: str = ""

    @property
    def dotted(self) -> str:
        return f"{self.section}.{self.json_key}"

    @property
    def default(self) -> Any:
        return getattr(AutoSwitchSettings(), self.field)


SETTING_SPECS: dict[str, SettingSpec] = {
    spec.dotted: spec
    for spec in (
        SettingSpec(
            "autoswitch",
            "threshold",
            "threshold",
            "float",
            50.0,
            99.9,
            help="Switch when the binding 5h/7d/30d window reaches this pct",
        ),
        SettingSpec(
            "autoswitch",
            "intervalSeconds",
            "interval_seconds",
            "float",
            15.0,
            3600.0,
            help="Poll interval for the ocswap auto loop, in seconds",
        ),
        SettingSpec(
            "autoswitch",
            "cooldownSeconds",
            "cooldown_seconds",
            "float",
            0.0,
            86400.0,
            help="Minimum seconds between proactive switches",
        ),
        SettingSpec(
            "autoswitch",
            "hysteresisPct",
            "hysteresis_pct",
            "float",
            0.0,
            50.0,
            help="A target must beat the active account by this many pct",
        ),
        SettingSpec(
            "autoswitch",
            "strategy",
            "strategy",
            "choice",
            choices=("best", "consume-first"),
            help="How auto-switch picks the target account",
        ),
        SettingSpec(
            "autoswitch",
            "includeApiKeyAccounts",
            "include_api_key_accounts",
            "bool",
            help="Allow rotating onto API-key accounts as a last resort",
        ),
        SettingSpec(
            "autoswitch",
            "unhealthyTicks",
            "unhealthy_ticks",
            "int",
            1,
            100,
            help="Consecutive failed polls before failover",
        ),
    )
}

_AUTOSWITCH_KEYS: dict[str, str] = {
    spec.field: spec.json_key for spec in SETTING_SPECS.values()
}

_BOOL_WORDS = {
    "true": True,
    "1": True,
    "yes": True,
    "false": False,
    "0": False,
    "no": False,
}


def settings_path(data_dir: Path) -> Path:
    return data_dir / SETTINGS_FILENAME


def _read_raw(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        _logger.warning("Could not read %s (%s); using defaults", path, exc)
        return {}
    return raw if isinstance(raw, dict) else {}


def _clamped(settings: AutoSwitchSettings) -> AutoSwitchSettings:
    def num(value: Any, default: float, lo: float, hi: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return float(min(max(value, lo), hi))

    kwargs: dict[str, Any] = {}
    for spec in SETTING_SPECS.values():
        val = getattr(settings, spec.field)
        if spec.kind in ("float", "int"):
            clamped = num(val, spec.default, spec.lo or 0.0, spec.hi or 1e9)
            kwargs[spec.field] = int(clamped) if spec.kind == "int" else clamped
        elif spec.kind == "bool":
            kwargs[spec.field] = bool(val)
        elif spec.kind == "choice":
            kwargs[spec.field] = val if val in spec.choices else spec.default
    return AutoSwitchSettings(**kwargs)


def load_settings(data_dir: Path) -> AutoSwitchSettings:
    raw = _read_raw(settings_path(data_dir))
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        return AutoSwitchSettings()
    kwargs = {}
    for field_name, json_key in _AUTOSWITCH_KEYS.items():
        if json_key in section:
            kwargs[field_name] = section[json_key]
    try:
        settings = AutoSwitchSettings(**kwargs)
    except TypeError:
        settings = AutoSwitchSettings()
    return _clamped(settings)


def save_settings(data_dir: Path, settings: AutoSwitchSettings) -> None:
    path = settings_path(data_dir)
    raw = _read_raw(path)
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        section = {}
    for field_name, json_key in _AUTOSWITCH_KEYS.items():
        section[json_key] = getattr(settings, field_name)
    raw["autoswitch"] = section
    atomic_write_json(path, raw)


def setting_spec(dotted_key: str) -> SettingSpec:
    spec = SETTING_SPECS.get(dotted_key)
    if spec is None:
        raise ConfigError(
            f"unknown setting '{dotted_key}'\nValid keys: {', '.join(SETTING_SPECS)}"
        )
    return spec


def parse_setting_value(spec: SettingSpec, raw_value: str) -> Any:
    if spec.kind == "bool":
        parsed = _BOOL_WORDS.get(raw_value.strip().lower())
        if parsed is None:
            raise ConfigError(
                f"{spec.dotted} expects true or false (or 1/0, yes/no), got '{raw_value}'"
            )
        return parsed
    if spec.kind == "choice":
        if raw_value not in spec.choices:
            raise ConfigError(
                f"{spec.dotted} must be one of {', '.join(spec.choices)}, got '{raw_value}'"
            )
        return raw_value
    if spec.kind in ("int", "float"):
        try:
            num = int(raw_value) if spec.kind == "int" else float(raw_value)
        except ValueError as exc:
            raise ConfigError(f"{spec.dotted} expects a {spec.kind}, got '{raw_value}'") from exc
        if (spec.lo is not None and num < spec.lo) or (spec.hi is not None and num > spec.hi):
            raise ConfigError(
                f"{spec.dotted} must be between {spec.lo} and {spec.hi}, got {num}"
            )
        return num
    return raw_value


def format_setting_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def effective_settings(data_dir: Path) -> list[tuple[SettingSpec, Any, bool]]:
    raw = _read_raw(settings_path(data_dir))
    section = raw.get("autoswitch") if isinstance(raw.get("autoswitch"), dict) else {}
    effective = load_settings(data_dir)
    rows: list[tuple[SettingSpec, Any, bool]] = []
    for spec in SETTING_SPECS.values():
        rows.append((spec, getattr(effective, spec.field), spec.json_key in section))
    return rows


def set_setting(data_dir: Path, dotted_key: str, raw_value: str) -> Any:
    spec = setting_spec(dotted_key)
    value = parse_setting_value(spec, raw_value)
    path = settings_path(data_dir)
    raw = _read_raw(path)
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        section = {}
    section[spec.json_key] = value
    raw["autoswitch"] = section
    atomic_write_json(path, raw)
    return value


def unset_setting(data_dir: Path, dotted_key: str) -> bool:
    spec = setting_spec(dotted_key)
    path = settings_path(data_dir)
    raw = _read_raw(path)
    section = raw.get("autoswitch")
    if not isinstance(section, dict) or spec.json_key not in section:
        return False
    section.pop(spec.json_key, None)
    if not section:
        raw.pop("autoswitch", None)
    atomic_write_json(path, raw)
    return True


def merged_with_cli(base: AutoSwitchSettings, args: Any) -> AutoSwitchSettings:
    """Apply explicit CLI flag overrides on top of loaded settings."""
    updates: dict[str, Any] = {}
    for arg_name, field_name in (
        ("interval", "interval_seconds"),
        ("threshold", "threshold"),
        ("cooldown", "cooldown_seconds"),
        ("strategy", "strategy"),
        ("include_api_key_accounts", "include_api_key_accounts"),
    ):
        val = getattr(args, arg_name, None)
        if val is not None:
            updates[field_name] = val
    if not updates:
        return base
    return _clamped(dataclasses.replace(base, **updates))
