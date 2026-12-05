"""Persistent per-account usage cache and adaptive poll planner."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opencswap import poll_policy
from opencswap.fsutil import FileLock, atomic_write_json
from opencswap.models import USAGE_RELOGIN_REQUIRED

STORE_FILENAME = "usage_store.json"
STORE_SCHEMA_VERSION = 1
RETRY_AFTER_MARGIN_S = 15.0


@dataclass
class UsageEntry:
    """Usage measurement + freshness + error state for one account slot."""

    slot: str
    last_good: dict[str, Any] | None = None
    fetched_at: float | None = None
    sentinel: str | None = None
    last_error: str | None = None
    next_poll_at: float | None = None
    poll_interval_s: float | None = None
    backoff_until: float | None = None
    last_429_at: float | None = None

    def age_s(self, now: float | None = None) -> float | None:
        if self.fetched_at is None:
            return None
        ref = time.time() if now is None else now
        return max(0.0, ref - self.fetched_at)

    def fresh(self, now: float | None = None) -> bool:
        age = self.age_s(now)
        return age is not None and age <= poll_policy.SERVE_TTL_S

    def decision_value(self) -> dict[str, Any] | str | None:
        """Return decision-grade usage dict or sentinel (None if unreadable/missing)."""
        if self.sentinel is not None:
            return self.sentinel
        return self.last_good


def plan_oversleeps_interval(entry: UsageEntry, now: float) -> bool:
    """Return True if a stored next_poll_at is further out than ACTIVE_MAX_INTERVAL_S."""
    if entry.next_poll_at is None:
        return False
    return (entry.next_poll_at - now) > poll_policy.ACTIVE_MAX_INTERVAL_S


def due_candidate(
    candidates: list[str],
    entries: dict[str, UsageEntry],
    now: float,
) -> str | None:
    """Pick the stalest due candidate slot, or None if none are due."""
    best_slot: str | None = None
    best_score = float("inf")
    for slot in candidates:
        entry = entries.get(slot)
        if entry is None:
            return slot
        if entry.backoff_until is not None and now < entry.backoff_until:
            continue
        if entry.fetched_at is None:
            return slot
        if entry.next_poll_at is not None and now < entry.next_poll_at:
            continue
        if entry.fetched_at < best_score:
            best_score = entry.fetched_at
            best_slot = slot
    return best_slot


class UsageStore:
    """JSON-backed per-slot usage cache at ``<data_dir>/cache/usage_store.json``."""

    def __init__(self, data_dir: Path) -> None:
        self.cache_dir = data_dir / "cache"
        self.path = self.cache_dir / STORE_FILENAME
        self.lock_path = self.cache_dir / ".usage_store.lock"

    def _read_raw(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {"schemaVersion": STORE_SCHEMA_VERSION, "accounts": {}}
        if not isinstance(raw, dict):
            return {"schemaVersion": STORE_SCHEMA_VERSION, "accounts": {}}
        if not isinstance(raw.get("accounts"), dict):
            raw["accounts"] = {}
        return raw

    def read_all(self) -> dict[str, UsageEntry]:
        raw = self._read_raw()
        out: dict[str, UsageEntry] = {}
        for slot, row in raw["accounts"].items():
            if not isinstance(row, dict):
                continue
            out[str(slot)] = UsageEntry(
                slot=str(slot),
                last_good=row.get("lastGood") if isinstance(row.get("lastGood"), dict) else None,
                fetched_at=row.get("fetchedAt"),
                sentinel=row.get("sentinel"),
                last_error=row.get("lastError"),
                next_poll_at=row.get("nextPollAt"),
                poll_interval_s=row.get("pollIntervalS"),
                backoff_until=row.get("backoffUntil"),
                last_429_at=row.get("last429At"),
            )
        return out

    def record_success(
        self,
        slot: str,
        usage: dict[str, Any],
        *,
        is_active: bool,
        threshold: float,
        now: float | None = None,
    ) -> UsageEntry:
        ts = time.time() if now is None else now
        with FileLock(self.lock_path):
            raw = self._read_raw()
            prev_row = raw["accounts"].get(str(slot)) or {}
            prev_usage = prev_row.get("lastGood")
            prev_interval = prev_row.get("pollIntervalS")
            last_429 = prev_row.get("last429At")
            recent_429 = (
                isinstance(last_429, (int, float))
                and (ts - float(last_429)) < poll_policy.RECENT_429_WINDOW_S
            )
            next_poll, interval = poll_policy.plan_after_fetch(
                prev_interval_s=prev_interval,
                prev_usage=prev_usage,
                new_usage=usage,
                is_active=is_active,
                threshold=threshold,
                recent_429=recent_429,
                now=ts,
            )
            row = {
                "lastGood": usage,
                "fetchedAt": ts,
                "sentinel": None,
                "lastError": None,
                "nextPollAt": next_poll,
                "pollIntervalS": interval,
                "backoffUntil": None,
                "last429At": last_429 if recent_429 else None,
            }
            raw["schemaVersion"] = STORE_SCHEMA_VERSION
            raw["accounts"][str(slot)] = row
            atomic_write_json(self.path, raw)
            return UsageEntry(
                slot=str(slot),
                last_good=usage,
                fetched_at=ts,
                sentinel=None,
                last_error=None,
                next_poll_at=next_poll,
                poll_interval_s=interval,
                backoff_until=None,
                last_429_at=row["last429At"],
            )

    def record_sentinel(self, slot: str, sentinel: str, *, now: float | None = None) -> UsageEntry:
        ts = time.time() if now is None else now
        with FileLock(self.lock_path):
            raw = self._read_raw()
            prev = raw["accounts"].get(str(slot)) or {}
            row = {
                "lastGood": prev.get("lastGood"),
                "fetchedAt": prev.get("fetchedAt"),
                "sentinel": sentinel,
                "lastError": sentinel,
                "nextPollAt": ts + (poll_policy.EXHAUSTED_INTERVAL_S if sentinel == USAGE_RELOGIN_REQUIRED else poll_policy.MIN_INTERVAL_S),
                "pollIntervalS": prev.get("pollIntervalS"),
                "backoffUntil": prev.get("backoffUntil"),
                "last429At": prev.get("last429At"),
            }
            raw["schemaVersion"] = STORE_SCHEMA_VERSION
            raw["accounts"][str(slot)] = row
            atomic_write_json(self.path, raw)
            return UsageEntry(
                slot=str(slot),
                last_good=row["lastGood"],
                fetched_at=row["fetchedAt"],
                sentinel=sentinel,
                last_error=sentinel,
                next_poll_at=row["nextPollAt"],
                poll_interval_s=row["pollIntervalS"],
                backoff_until=row["backoffUntil"],
                last_429_at=row["last429At"],
            )

    def record_error(
        self,
        slot: str,
        error_kind: str,
        *,
        retry_after: float | None = None,
        now: float | None = None,
    ) -> UsageEntry:
        ts = time.time() if now is None else now
        with FileLock(self.lock_path):
            raw = self._read_raw()
            prev = raw["accounts"].get(str(slot)) or {}
            is_429 = error_kind == "http-429"
            if is_429:
                wait_s = (
                    max(retry_after + RETRY_AFTER_MARGIN_S, poll_policy.EDGE_BACKOFF_S)
                    if retry_after is not None and retry_after > 0
                    else poll_policy.EDGE_BACKOFF_S
                )
                backoff_until = ts + wait_s
                last_429 = ts
            else:
                backoff_until = ts + 60.0
                last_429 = prev.get("last429At")

            row = {
                "lastGood": prev.get("lastGood"),
                "fetchedAt": prev.get("fetchedAt"),
                "sentinel": None,
                "lastError": error_kind,
                "nextPollAt": backoff_until,
                "pollIntervalS": prev.get("pollIntervalS"),
                "backoffUntil": backoff_until,
                "last429At": last_429,
            }
            raw["schemaVersion"] = STORE_SCHEMA_VERSION
            raw["accounts"][str(slot)] = row
            atomic_write_json(self.path, raw)
            return UsageEntry(
                slot=str(slot),
                last_good=row["lastGood"],
                fetched_at=row["fetchedAt"],
                sentinel=None,
                last_error=error_kind,
                next_poll_at=backoff_until,
                poll_interval_s=row["pollIntervalS"],
                backoff_until=backoff_until,
                last_429_at=last_429,
            )

    def drop_slot(self, slot: str) -> None:
        with FileLock(self.lock_path):
            raw = self._read_raw()
            if str(slot) in raw["accounts"]:
                raw["accounts"].pop(str(slot), None)
                atomic_write_json(self.path, raw)

    def clear_sentinel(self, slot: str) -> None:
        with FileLock(self.lock_path):
            raw = self._read_raw()
            row = raw["accounts"].get(str(slot))
            if isinstance(row, dict) and row.get("sentinel") is not None:
                row["sentinel"] = None
                row["lastError"] = None
                row["nextPollAt"] = None
                atomic_write_json(self.path, raw)
