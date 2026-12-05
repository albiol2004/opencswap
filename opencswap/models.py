"""Data models and usage helpers for opencswap."""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

_ALIAS_RE = re.compile(r"^[a-z0-9_.-]+$")

SCHEMA_VERSION = 1

USAGE_NO_CREDENTIALS = "no credentials"
USAGE_TOKEN_EXPIRED = "token expired"
USAGE_API_KEY = "api key"
USAGE_RELOGIN_REQUIRED = "re-login needed"
USAGE_NO_GO_PLAN = "no go plan"


def get_timestamp() -> str:
    """Return current UTC ISO-8601 timestamp."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_alias(name: str) -> str:
    """Lowercase and validate a proposed account alias."""
    normalized = name.strip().lower()
    if not normalized:
        raise ValueError("alias cannot be empty")
    if normalized.isdigit():
        raise ValueError(
            f"alias '{name}' cannot be purely numeric (reserved for slot numbers)"
        )
    if normalized.startswith("-"):
        raise ValueError(
            f"alias '{name}' cannot start with '-' (would be read as a flag)"
        )
    if not _ALIAS_RE.match(normalized):
        raise ValueError(
            f"alias '{name}' may only contain letters, digits, '-', '_', and '.'"
        )
    return normalized


def credential_fingerprint(cred_value: dict | None) -> str | None:
    """Return a stable SHA-256 fingerprint of a credential's refresh/key lineage."""
    if not isinstance(cred_value, dict):
        return None
    refresh = cred_value.get("refresh")
    if isinstance(refresh, str) and refresh:
        return hashlib.sha256(f"rt:{refresh}".encode("utf-8")).hexdigest()[:16]
    raw = json.dumps(cred_value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def parse_reset_ts(value: str | int | float | None) -> float | None:
    """Parse a reset timestamp (ISO string or epoch seconds/milliseconds) to epoch seconds."""
    if value is None or value == 0:
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        if v <= 0:
            return None
        # Epoch ms vs s heuristic
        return v / 1000.0 if v > 1e11 else v
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def ms_to_iso(ms: int | float | None) -> str | None:
    """Convert epoch milliseconds to UTC ISO-8601 string."""
    if not ms or not isinstance(ms, (int, float)) or ms <= 0:
        return None
    return (
        datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def format_countdown(seconds: float) -> str:
    """Format remaining seconds concisely (e.g. '2d 4h', '3h 15m', '12m')."""
    if seconds <= 0:
        return "now"
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m = s // 60
    if d > 0:
        return f"{d}d {h}h"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"


def format_age(fetched_at_ms: int) -> str:
    """Format an epoch-ms age concisely (e.g. '3m ago')."""
    age_s = max(0.0, time.time() - (fetched_at_ms / 1000.0))
    if age_s < 60:
        return f"{int(age_s)}s ago"
    if age_s < 3600:
        return f"{int(age_s // 60)}m ago"
    if age_s < 86400:
        return f"{int(age_s // 3600)}h ago"
    return f"{int(age_s // 86400)}d ago"


def fresh_reset_strings(window: dict, now: float | None = None) -> tuple[str, str] | None:
    """Return ``(countdown, local_clock)`` for a usage window dict, or None."""
    now = time.time() if now is None else now
    ts = parse_reset_ts(window.get("resets_at") or window.get("resetsAt"))
    if ts is None:
        return None
    countdown = format_countdown(ts - now)
    local_dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
    clock = local_dt.strftime("%b %d %H:%M") if (ts - now) > 86400 else local_dt.strftime("%H:%M")
    return countdown, clock


def relevant_windows(usage: dict | None) -> list[tuple[str, float, str | None]]:
    """Extract ``(label, effective_pct, resets_at_iso)`` for OpenCode Go windows.

    OpenCode Go exposes ``rolling`` (5h), ``weekly`` (7d), and ``monthly`` (30d).
    If a window has ``limited=True``, its effective utilization is 100.0%.
    """
    if not isinstance(usage, dict):
        return []
    out: list[tuple[str, float, str | None]] = []
    for key, label in (("rolling", "5h"), ("weekly", "7d"), ("monthly", "30d")):
        w = usage.get(key)
        if not isinstance(w, dict):
            continue
        raw_pct = w.get("pct")
        if raw_pct is None:
            raw_pct = w.get("percent")
        if raw_pct is None or isinstance(raw_pct, bool):
            continue
        pct = float(raw_pct)
        if w.get("limited"):
            pct = max(pct, 100.0)
        pct = max(0.0, min(100.0, pct))
        resets = w.get("resets_at")
        if not resets and w.get("resetsAt"):
            resets = ms_to_iso(w.get("resetsAt"))
        out.append((label, pct, resets))
    return out


def account_headroom(usage: dict | None) -> float | None:
    """Return remaining percentage headroom of the binding window, or None."""
    windows = relevant_windows(usage)
    if not windows:
        return None
    worst_pct = max(pct for _, pct, _ in windows)
    return max(0.0, 100.0 - worst_pct)


def binding_pct(usage: dict | None) -> float | None:
    """Return utilization percentage of the binding (worst) window, or None."""
    h = account_headroom(usage)
    return None if h is None else 100.0 - h


@dataclass
class AccountRecord:
    """Managed OpenCode account slot stored in sequence.json."""

    number: int
    credential_id: str
    email: str = ""
    label: str = "Default"
    account_id: str = ""
    org_id: str = ""
    org_name: str = ""
    server: str = "https://opencode.ai/console"
    kind: str = "oauth"  # "oauth" | "api_key"
    alias: str = ""
    disabled: bool = False
    added: str = ""

    @property
    def display_name(self) -> str:
        if self.alias:
            return self.alias
        if self.email:
            return self.email
        return self.label or self.credential_id

    @property
    def display_tag(self) -> str:
        return self.org_name or self.label or "Default"

    @property
    def console_url(self) -> str:
        base = (self.server or "https://opencode.ai/console").rstrip("/")
        if self.org_id:
            return f"{base}/{self.org_id}/activity/overview"
        return base

    @classmethod
    def from_dict(cls, number: int, data: dict) -> AccountRecord:
        return cls(
            number=number,
            credential_id=data.get("credentialId", ""),
            email=data.get("email", "") or "",
            label=data.get("label", "") or "Default",
            account_id=data.get("accountId", "") or "",
            org_id=data.get("orgId", "") or "",
            org_name=data.get("orgName", "") or "",
            server=data.get("server", "") or "https://opencode.ai/console",
            kind=data.get("kind", "oauth") or "oauth",
            alias=data.get("alias", "") or "",
            disabled=bool(data.get("disabled", False)),
            added=data.get("added", "") or "",
        )

    def to_dict(self) -> dict:
        out = {
            "credentialId": self.credential_id,
            "email": self.email,
            "label": self.label,
            "accountId": self.account_id,
            "orgId": self.org_id,
            "orgName": self.org_name,
            "server": self.server,
            "kind": self.kind,
            "added": self.added,
        }
        if self.alias:
            out["alias"] = self.alias
        if self.disabled:
            out["disabled"] = True
        return out
