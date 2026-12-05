"""Auto-switch engine for OpenCode accounts (replicates cswap's AutoSwitchEngine)."""

from __future__ import annotations

import enum
import json
import logging
import math
import random
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar

from opencswap import poll_policy
from opencswap.exceptions import OpenCSwapError
from opencswap.fsutil import FileLock, atomic_write_json
from opencswap.models import (
    SCHEMA_VERSION,
    USAGE_API_KEY,
    USAGE_NO_GO_PLAN,
    USAGE_RELOGIN_REQUIRED,
    account_headroom,
    binding_pct,
    parse_reset_ts,
    relevant_windows,
)
from opencswap.poll_policy import ESCALATION_MARGIN_PCT, RESET_SLACK_S, limiting_reset_ts
from opencswap.settings import AutoSwitchSettings
from opencswap.switcher import OpenCodeAccountSwitcher
from opencswap.usage_store import due_candidate, plan_oversleeps_interval

STATE_FILENAME = "autoswitch_state.json"
STATE_SCHEMA_VERSION = 1

MAX_SLEEP_S = poll_policy.EXHAUSTED_INTERVAL_S
NO_RESET_FALLBACK_S = 300.0
RECOVERY_HYSTERESIS_S = 300.0
RECOVERY_HORIZON_S = 4 * 3600.0
HORIZON_HEADROOM_RATIO = 2.0
SPENT_HEADROOM_PCT = 3.0

_logger = logging.getLogger("opencswap")


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def pct_label(value: float) -> str:
    return f"{value:.10g}"


def _window_pcts(usage: dict | None) -> dict[str, float]:
    return {name: pct for name, pct, _ in relevant_windows(usage)}


def _weekly_reset_ts(usage: dict | str | None, now: float) -> float | None:
    """Epoch of an account's 7-day (or 30-day fallback) window reset, or None."""
    if not isinstance(usage, dict):
        return None
    for key in ("weekly", "monthly"):
        window = usage.get(key)
        if isinstance(window, dict):
            ts = parse_reset_ts(window.get("resets_at") or window.get("resetsAt"))
            if ts is not None and ts > now:
                return ts
    return None


def _binding_recovery_ts(usage: dict | str | None, now: float) -> float:
    """Epoch when the account's binding (highest-pct) window resets, or ``inf``."""
    windows = relevant_windows(usage if isinstance(usage, dict) else None)
    if not windows:
        return float("inf")
    _label, _pct, resets_at = max(windows, key=lambda w: w[1])
    ts = parse_reset_ts(resets_at)
    return ts if ts is not None and ts > now else float("inf")


def _recovery_is_useful(
    candidate_recovery_ts: float,
    active_recovery_ts: float,
    active_headroom: float,
    best_candidate_headroom: float,
    now: float,
) -> bool:
    if (
        active_headroom <= SPENT_HEADROOM_PCT
        and best_candidate_headroom <= SPENT_HEADROOM_PCT
    ):
        return True
    return (
        candidate_recovery_ts - now <= RECOVERY_HORIZON_S
        or active_recovery_ts - now <= RECOVERY_HORIZON_S
    )


def _every_account_above_threshold(
    candidates: Sequence[str],
    headroom: dict[str, float | None],
    active_headroom: float | None,
    threshold: float,
) -> bool:
    if active_headroom is None or (100.0 - active_headroom) < threshold:
        return False
    measured = [headroom.get(n) for n in candidates if headroom.get(n) is not None]
    if not measured:
        return False
    return all((100.0 - h) >= threshold for h in measured)


def _headroom_by_account(usage: dict[str, dict | str | None]) -> dict[str, float | None]:
    return {
        num: account_headroom(val if isinstance(val, dict) else None)
        for num, val in usage.items()
    }


def _ref(number: str, email: str) -> dict:
    return {"number": int(number), "email": email}


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AutoSwitchEvent:
    kind: ClassVar[str] = "event"
    ts: str = field(default_factory=_now_iso, kw_only=True)

    def _fields(self) -> dict:
        return {}

    def to_json(self) -> dict:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "event": self.kind,
            "ts": self.ts,
            **self._fields(),
        }

    def human(self) -> str:
        return self.kind


@dataclass(frozen=True)
class PollEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "poll"
    active: dict | None
    headroom: dict[str, float | None]
    threshold: float
    fetch_errors: dict[str, str] = field(default_factory=dict)
    windows: dict[str, dict[str, float]] = field(default_factory=dict)

    def _fields(self) -> dict:
        fields = {
            "active": self.active,
            "headroomPct": self.headroom,
            "threshold": self.threshold,
        }
        if self.fetch_errors:
            fields["fetchErrors"] = self.fetch_errors
        if self.windows:
            fields["windowsPct"] = self.windows
        return fields

    def _describe(self, num: str) -> str:
        wins = self.windows.get(num)
        if wins:
            return " · ".join(f"{name} {pct:.0f}%" for name, pct in wins.items())
        h = self.headroom.get(num)
        if h is not None:
            return f"{100 - h:.0f}%"
        err = self.fetch_errors.get(num)
        return f"? ({err})" if err else "?"

    def human(self) -> str:
        if self.active is None:
            return "poll: no active account"
        num = self.active.get("number")
        h = self.headroom.get(str(num))
        if h is not None:
            used = f"{100 - h:.0f}% used"
        else:
            err = self.fetch_errors.get(str(num))
            used = f"usage unknown ({err})" if err else "usage unknown"
        others = ", ".join(
            f"#{n}: {self._describe(n)}"
            for n in self.headroom
            if n != str(num)
        )
        tail = f" | others: {others}" if others else ""
        ident = self.active.get("email") or f"#{num}"
        return (
            f"Account-{num} ({ident}): {used} "
            f"(switch at {pct_label(self.threshold)}%){tail}"
        )


@dataclass(frozen=True)
class SwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "switch"
    trigger: str
    from_ref: dict | None
    to_ref: dict | None
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False

    def _fields(self) -> dict:
        return {
            "trigger": self.trigger,
            "from": self.from_ref,
            "to": self.to_ref,
            "warnings": self.warnings,
            "dryRun": self.dry_run,
        }

    def human(self) -> str:
        src = f"Account-{self.from_ref.get('number')}" if self.from_ref else "(none)"
        dst_ident = self.to_ref.get("email") or self.to_ref.get("label") or "" if self.to_ref else ""
        dst = (
            f"Account-{self.to_ref.get('number')} ({dst_ident})"
            if self.to_ref
            else "?"
        )
        prefix = "[dry-run] would switch" if self.dry_run else "Switched"
        return f"{prefix} {src} -> {dst} ({self.trigger})"


@dataclass(frozen=True)
class NoSwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "no-switch"
    reason: str
    detail: str = ""

    def _fields(self) -> dict:
        return {"reason": self.reason, "detail": self.detail}

    def human(self) -> str:
        return f"no switch: {self.reason}" + (f" ({self.detail})" if self.detail else "")


@dataclass(frozen=True)
class QuarantineEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "account-quarantined"
    number: str
    email: str
    reason: str

    def _fields(self) -> dict:
        return {"number": self.number, "email": self.email, "reason": self.reason}

    def human(self) -> str:
        return (
            f"Account-{self.number} ({self.email}) quarantined: {self.reason}. "
            "Run 'ocswap login' to re-authenticate."
        )


@dataclass(frozen=True)
class UnquarantineEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "account-unquarantined"
    number: str
    email: str
    reason: str = "credentials-replaced"

    def _fields(self) -> dict:
        return {"number": self.number, "email": self.email, "reason": self.reason}

    def human(self) -> str:
        return f"Account-{self.number} ({self.email}) back in rotation ({self.reason})"


@dataclass(frozen=True)
class AllExhaustedEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "all-exhausted"
    earliest_reset_at: str | None

    def _fields(self) -> dict:
        return {"earliestResetAt": self.earliest_reset_at}

    def human(self) -> str:
        if self.earliest_reset_at:
            return f"all accounts exhausted; earliest reset {self.earliest_reset_at}"
        return "all accounts exhausted; no reset time known"


@dataclass(frozen=True)
class SleepEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "sleep"
    seconds: float
    until: str

    def _fields(self) -> dict:
        return {"seconds": round(self.seconds, 1), "until": self.until}

    def human(self) -> str:
        return f"sleeping {self.seconds / 60:.0f}m (until {self.until})"


@dataclass(frozen=True)
class ErrorEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "error"
    message: str
    transient: bool = True

    def _fields(self) -> dict:
        return {"message": self.message, "transient": self.transient}

    def human(self) -> str:
        return f"error: {self.message}" + (" (will retry)" if self.transient else "")


class TickOutcome(enum.Enum):
    SWITCHED = 0
    ERROR = 1
    NO_ACTION = 2
    BLOCKED = 3


class AutoSwitchEngine:
    """Threshold-policy auto-switcher over :class:`OpenCodeAccountSwitcher`."""

    def __init__(
        self,
        switcher: OpenCodeAccountSwitcher,
        settings: AutoSwitchSettings,
        on_event: Callable[[AutoSwitchEvent], None],
        *,
        dry_run: bool = False,
        state_path: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.switcher = switcher
        self.settings = settings
        self.switcher.set_poll_policy_inputs(settings.threshold)
        self.on_event = on_event
        self.dry_run = dry_run
        self.state_path = state_path or (switcher.data_dir / STATE_FILENAME)
        self.clock = clock
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._unhealthy_ticks = 0
        self._sleep_until_ts: float | None = None
        self._blocked_wait_long = False

    def _state_lock(self) -> FileLock:
        return FileLock(self.state_path.parent / ".autoswitch_state.lock")

    def read_state(self) -> dict:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _mutate_state(self, mutator: Callable[[dict], None]) -> dict:
        with self._state_lock():
            state = self.read_state()
            state["schemaVersion"] = STATE_SCHEMA_VERSION
            mutator(state)
            atomic_write_json(self.state_path, state)
            return state

    def _quarantine(self, number: str, email: str, reason: str) -> None:
        fp = self.switcher.credential_fingerprint_for(number)

        def add(state: dict) -> None:
            state.setdefault("quarantine", {})[number] = {
                "email": email,
                "reason": reason,
                "at": _now_iso(),
                "refreshTokenFingerprint": fp,
            }

        self._mutate_state(add)
        self._emit(QuarantineEvent(number=number, email=email, reason=reason))

    def _release_recovered_quarantines(self, state: dict) -> dict:
        quarantine = state.get("quarantine")
        if not isinstance(quarantine, dict) or not quarantine:
            return state
        to_release: list[tuple[str, str, str]] = []
        for number, entry in quarantine.items():
            rec = self.switcher.get_record(number, sync=False)
            if rec is None or rec.email != entry.get("email"):
                to_release.append((number, entry.get("email", ""), "account-replaced"))
                continue
            fp = self.switcher.credential_fingerprint_for(number)
            if fp != entry.get("refreshTokenFingerprint"):
                to_release.append((number, rec.email, "credentials-replaced"))
                self.switcher.store.clear_sentinel(number)
        if not to_release:
            return state

        def drop(s: dict) -> None:
            q = s.get("quarantine")
            if isinstance(q, dict):
                for number, _, _ in to_release:
                    q.pop(number, None)

        state = self._mutate_state(drop)
        for number, email, reason in to_release:
            self._emit(UnquarantineEvent(number=number, email=email, reason=reason))
        return state

    def tick(self) -> TickOutcome:
        try:
            return self._tick_inner()
        except OpenCSwapError as exc:
            self._emit(ErrorEvent(message=str(exc), transient=True))
            return TickOutcome.ERROR
        except Exception as exc:  # pragma: no cover
            self._emit(ErrorEvent(message=f"{type(exc).__name__}: {exc}", transient=True))
            return TickOutcome.ERROR

    def _tick_inner(self) -> TickOutcome:
        self._sleep_until_ts = None
        self._blocked_wait_long = False
        settings = self.settings
        state = self.read_state()
        if not self.dry_run:
            state = self._release_recovered_quarantines(state)
        quarantine_map = state.get("quarantine") if isinstance(state.get("quarantine"), dict) else {}
        quarantined = set(quarantine_map)

        current = self.switcher.current_account_number()
        if current is None:
            self._emit(PollEvent(active=None, headroom={}, threshold=settings.threshold))
            self._emit(
                NoSwitchEvent(
                    reason="no-active-account",
                    detail="log in with 'ocswap login' or 'ocswap add' first",
                )
            )
            return TickOutcome.NO_ACTION

        current_email = self.switcher.account_email(current)
        active_ref = _ref(current, current_email)

        entries, usage, headroom = self._collect_scheduled_usage(
            current, quarantined, threshold=settings.threshold
        )

        # Quarantine any candidate whose usage reported relogin_required
        if not self.dry_run:
            for num, val in list(usage.items()):
                if val == USAGE_RELOGIN_REQUIRED and num not in quarantined and num != current:
                    self._quarantine(num, self.switcher.account_email(num), "invalid_grant")
                    quarantined.add(num)

        self._emit(
            PollEvent(
                active=active_ref,
                headroom=headroom,
                threshold=settings.threshold,
                fetch_errors={
                    num: entry.last_error
                    for num, entry in entries.items()
                    if usage.get(num) is None and entry.last_error
                },
                windows={
                    num: pcts
                    for num, value in usage.items()
                    if (pcts := _window_pcts(value if isinstance(value, dict) else None))
                },
            )
        )

        if not self.dry_run:
            try:
                self.switcher.build_widget_payload(
                    fetch=set(),
                    now=self.clock(),
                    auto_service_active=True,
                    quarantined=quarantine_map,
                )
            except Exception:
                pass

        if (
            self.switcher.account_kind_for(current) == "api_key"
            and not settings.include_api_key_accounts
        ):
            self._emit(
                NoSwitchEvent(
                    reason="active-api-key",
                    detail="API-key accounts have no Go quota to watch",
                )
            )
            return TickOutcome.NO_ACTION

        active_headroom = headroom.get(current)
        if active_headroom is not None:
            self._unhealthy_ticks = 0
            utilization = 100.0 - active_headroom
            if utilization < settings.threshold:
                if settings.strategy != "consume-first":
                    self._emit(
                        NoSwitchEvent(
                            reason="below-threshold",
                            detail=f"{pct_label(utilization)}% < {pct_label(settings.threshold)}%",
                        )
                    )
                    return TickOutcome.NO_ACTION
                trigger = "consume-first"
            else:
                trigger = "at-limit" if active_headroom <= 0 else "proactive"
        else:
            if usage.get(current) == USAGE_NO_GO_PLAN:
                trigger = "failover"
            else:
                self._unhealthy_ticks += 1
                if self._unhealthy_ticks < settings.unhealthy_ticks:
                    self._emit(
                        NoSwitchEvent(
                            reason="active-usage-unknown",
                            detail=f"{self._unhealthy_ticks}/{settings.unhealthy_ticks} before failover",
                        )
                    )
                    return TickOutcome.NO_ACTION
                trigger = "failover"

        if trigger in ("proactive", "consume-first") and self._in_cooldown(state):
            self._emit(NoSwitchEvent(reason="cooldown"))
            return TickOutcome.NO_ACTION

        candidates = [
            num
            for num in self.switcher.switchable_account_numbers()
            if num != current and num not in quarantined
        ]
        oauth_candidates = [
            n for n in candidates if self.switcher.account_kind_for(n) != "api_key"
        ]
        api_key_candidates = (
            [n for n in candidates if self.switcher.account_kind_for(n) == "api_key"]
            if settings.include_api_key_accounts
            else []
        )

        if trigger == "consume-first" and not oauth_candidates and active_headroom is not None:
            self._emit(
                NoSwitchEvent(
                    reason="below-threshold",
                    detail=f"{pct_label(100.0 - active_headroom)}% < {pct_label(settings.threshold)}%",
                )
            )
            return TickOutcome.NO_ACTION

        if not oauth_candidates and not api_key_candidates:
            self._blocked_wait_long = True
            self._emit(NoSwitchEvent(reason="no-candidates"))
            return TickOutcome.BLOCKED

        consume_first = settings.strategy == "consume-first"

        def _rank(**kw):
            recovered = self._left_account_recovered(
                state,
                kw["usage"],
                kw["headroom"],
                kw["active_headroom"],
                kw["settings"],
                kw["now"],
                kw["current"],
            )
            no_return = self._no_return_account(
                trigger,
                state,
                kw["headroom"],
                kw["active_headroom"],
                recovered,
                kw["settings"],
                kw["current"],
            )
            ranked = self._rank_candidates(no_return=no_return, **kw)
            if no_return is not None and not ranked[0] and recovered:
                unbarred = self._rank_candidates(no_return=None, **kw)
                if unbarred[0]:
                    return unbarred
            return ranked

        decided_now = self.clock()
        ordered, any_known, active_reset_ts = _rank(
            trigger=trigger,
            consume_first=consume_first,
            oauth_candidates=oauth_candidates,
            usage=usage,
            headroom=headroom,
            current=current,
            active_headroom=active_headroom,
            settings=settings,
            now=decided_now,
        )

        if trigger == "consume-first" and ordered:
            entries = self.switcher.usage_entries_by_account(
                fetch={current, *candidates}, now=self.clock()
            )
            usage = {num: entry.decision_value() for num, entry in entries.items()}
            headroom = _headroom_by_account(usage)
            active_headroom = headroom.get(current)
            decided_now = self.clock()
            ordered, any_known, active_reset_ts = _rank(
                trigger=trigger,
                consume_first=consume_first,
                oauth_candidates=oauth_candidates,
                usage=usage,
                headroom=headroom,
                current=current,
                active_headroom=active_headroom,
                settings=settings,
                now=decided_now,
            )

        if not ordered and api_key_candidates and trigger != "consume-first":
            ordered = api_key_candidates

        if not ordered:
            if not any_known:
                self._emit(
                    NoSwitchEvent(
                        reason="no-comparison",
                        detail="no candidate has readable usage",
                    )
                )
                return TickOutcome.BLOCKED
            if trigger == "consume-first":
                if active_reset_ts is None:
                    self._emit(
                        NoSwitchEvent(
                            reason="reset-unknown",
                            detail="active account's weekly reset time is unknown",
                        )
                    )
                    return TickOutcome.NO_ACTION
                self._emit(
                    NoSwitchEvent(
                        reason="already-consuming-soonest",
                        detail="no sooner-resetting account with room to spare",
                    )
                )
                return TickOutcome.NO_ACTION

            candidate_headrooms = [headroom.get(n) for n in oauth_candidates]
            truly_exhausted = all(h is not None and h <= 0 for h in candidate_headrooms)
            if not truly_exhausted:
                self._emit(
                    NoSwitchEvent(
                        reason="no-qualifying-candidate",
                        detail=(
                            "no candidate is below threshold and better than the active "
                            "account by the hysteresis margin"
                        ),
                    )
                )
                return TickOutcome.BLOCKED
            self._blocked_wait_long = True
            earliest = self._earliest_recovery(usage)
            if earliest is not None:
                self._sleep_until_ts = earliest.timestamp() + RESET_SLACK_S
            self._emit(
                AllExhaustedEvent(
                    earliest_reset_at=(
                        earliest.isoformat().replace("+00:00", "Z") if earliest else None
                    )
                )
            )
            return TickOutcome.BLOCKED

        left_snapshot = (
            active_headroom,
            _binding_recovery_ts(usage.get(current), decided_now),
        )
        transient_failure = False
        for num in ordered:
            email = self.switcher.account_email(num)
            if trigger == "consume-first":
                entry = entries.get(num)
                if entry is None or not entry.fresh(self.clock()):
                    self._emit(
                        NoSwitchEvent(
                            reason="stale-usage",
                            detail=f"account {num} usage could not be refreshed this tick",
                        )
                    )
                    return TickOutcome.NO_ACTION
            if self.dry_run:
                return self._perform(num, email, trigger, left_snapshot)
            status = self.switcher.freshen_slot(num, now_ms=self.clock() * 1000.0)
            if status == "invalid_grant":
                self._quarantine(num, email, "invalid_grant")
                continue
            if status == "transient":
                transient_failure = True
                continue
            return self._perform(num, email, trigger, left_snapshot)

        if transient_failure:
            self._emit(
                ErrorEvent(
                    message="could not freshen any candidate (network?)",
                    transient=True,
                )
            )
            return TickOutcome.ERROR
        self._emit(NoSwitchEvent(reason="no-viable-target"))
        return TickOutcome.BLOCKED

    def _no_return_account(
        self,
        trigger: str,
        state: dict,
        headroom: dict[str, float | None],
        active_headroom: float | None,
        recovered: bool,
        settings: AutoSwitchSettings,
        current: str | None = None,
    ) -> str | None:
        came_from = state.get("lastSwitchFrom")
        if trigger not in ("proactive", "consume-first") or came_from is None:
            return None
        landed_on = state.get("lastSwitchTo")
        if landed_on is not None and current is not None and str(landed_on) != str(current):
            return None
        barred = str(came_from)
        if not recovered:
            return barred
        left_headroom = headroom.get(barred)
        if left_headroom is not None:
            if active_headroom is not None:
                if left_headroom >= active_headroom * HORIZON_HEADROOM_RATIO:
                    return None
            elif left_headroom > 100.0 - settings.threshold:
                return None
        return barred

    def _left_account_recovered(
        self,
        state: dict,
        usage: dict[str, dict | str | None],
        headroom: dict[str, float | None],
        active_headroom: float | None,
        settings: AutoSwitchSettings,
        now: float,
        current: str | None = None,
    ) -> bool:
        came_from = state.get("lastSwitchFrom")
        if came_from is None or "leftHeadroom" not in state:
            return True
        barred = str(came_from)
        h = headroom.get(barred)
        left_headroom = state.get("leftHeadroom")
        left_recovery = state.get("leftRecoveryAt")
        left_trigger = state.get("leftTrigger")
        is_failover = (
            left_trigger == "failover"
            if left_trigger is not None
            else (left_headroom is None and left_recovery is None)
        )
        if is_failover:
            if h is not None and h > 100.0 - settings.threshold:
                return True
            peer_recovery_ts = _binding_recovery_ts(usage.get(barred), now)
            active_recovery_ts = _binding_recovery_ts(usage.get(current), now)
            return (
                math.isfinite(active_recovery_ts)
                or peer_recovery_ts - now <= RECOVERY_HORIZON_S
            ) and peer_recovery_ts < active_recovery_ts - RECOVERY_HYSTERESIS_S

        if h is not None:
            if active_headroom is not None:
                if h > active_headroom * HORIZON_HEADROOM_RATIO + SPENT_HEADROOM_PCT:
                    return True
            elif h > 100.0 - settings.threshold:
                return True
        if (
            isinstance(left_headroom, (int, float))
            and h is not None
            and h >= min(left_headroom + SPENT_HEADROOM_PCT, 100.0)
        ):
            return True
        was = left_recovery if isinstance(left_recovery, (int, float)) else float("inf")
        return _binding_recovery_ts(usage.get(barred), now) < was - RECOVERY_HYSTERESIS_S

    def _rank_candidates(
        self,
        *,
        trigger: str,
        consume_first: bool,
        oauth_candidates: list[str],
        no_return: str | None,
        usage: dict[str, dict | str | None],
        headroom: dict[str, float | None],
        current: str,
        active_headroom: float | None,
        settings: AutoSwitchSettings,
        now: float,
    ) -> tuple[list[str], bool, float | None]:
        active_reset_ts = _weekly_reset_ts(usage.get(current), now) if consume_first else None
        all_above = _every_account_above_threshold(
            oauth_candidates, headroom, active_headroom, settings.threshold
        )
        best_candidate_headroom = max(
            (h for h in map(headroom.get, oauth_candidates) if h is not None),
            default=0.0,
        )
        active_recovery_ts = (
            _binding_recovery_ts(usage.get(current), now) if all_above else 0.0
        )

        qualifying: list[tuple[tuple, str]] = []
        fallback: list[tuple[tuple, str]] = []
        any_known = False

        for num in oauth_candidates:
            h = headroom.get(num)
            if h is None:
                continue
            any_known = True
            if h <= 0 or num == no_return:
                continue
            reset_ts = _weekly_reset_ts(usage.get(num), now) if consume_first else None
            recovery_ts = _binding_recovery_ts(usage.get(num), now) if all_above else 0.0

            if trigger in ("proactive", "consume-first"):
                if (100.0 - h) >= settings.threshold and not all_above:
                    continue
                if all_above:
                    by_recovery = _recovery_is_useful(
                        recovery_ts,
                        active_recovery_ts,
                        active_headroom or 0.0,
                        best_candidate_headroom,
                        now,
                    )
                    if by_recovery:
                        if recovery_ts >= active_recovery_ts - RECOVERY_HYSTERESIS_S:
                            continue
                    else:
                        if h < (active_headroom or 0.0) * HORIZON_HEADROOM_RATIO:
                            if (
                                (active_headroom or 0.0) <= SPENT_HEADROOM_PCT
                                and h >= (active_headroom or 0.0)
                                and recovery_ts < active_recovery_ts - RECOVERY_HYSTERESIS_S
                            ):
                                fallback.append(((0, recovery_ts, -h), num))
                            continue
                elif consume_first:
                    if reset_ts is None or active_reset_ts is None or reset_ts >= active_reset_ts:
                        continue
                elif active_headroom is not None:
                    if h - active_headroom < settings.hysteresis_pct:
                        continue

            if all_above and trigger in ("proactive", "consume-first"):
                key: tuple = (0, recovery_ts, -h) if by_recovery else (1, -h, recovery_ts)
            elif consume_first:
                key = (reset_ts if reset_ts is not None else float("inf"), -h)
            else:
                key = (-h,)
            qualifying.append((key, num))

        qualifying = qualifying or fallback
        qualifying.sort(key=lambda t: t[0])
        return [num for _, num in qualifying], any_known, active_reset_ts

    def _collect_scheduled_usage(
        self,
        current: str,
        quarantined: set[str],
        *,
        threshold: float,
    ) -> tuple[dict, dict[str, dict | str | None], dict[str, float | None]]:
        now = self.clock()
        candidates = [
            n
            for n in self.switcher.switchable_account_numbers()
            if n != current and n not in quarantined
        ]

        pre = self.switcher.usage_entries_by_account(fetch=set(), now=now)
        plan: set[str] = set()
        active_pre = pre.get(current)
        stale_candidate_plan = (
            active_pre is not None
            and (active_pre.age_s(now) or 0.0) >= poll_policy.ACTIVE_MAX_INTERVAL_S
            and (active_pre.poll_interval_s or 0.0) > poll_policy.ACTIVE_MAX_INTERVAL_S
            and (binding_pct(active_pre.last_good) or 0.0) < 100.0
        )
        if (
            active_pre is None
            or active_pre.fetched_at is None
            or stale_candidate_plan
            or plan_oversleeps_interval(active_pre, now)
            or (active_pre.next_poll_at is not None and now >= active_pre.next_poll_at)
            or (
                active_pre.next_poll_at is None
                and (active_pre.age_s(now) or 0.0) >= poll_policy.MIN_INTERVAL_S
            )
        ):
            plan.add(current)

        pick = due_candidate(candidates, pre, now)
        if pick is not None:
            plan.add(pick)

        entries = self.switcher.usage_entries_by_account(
            fetch=plan, scheduled=not stale_candidate_plan, now=now
        )
        usage = {num: entry.decision_value() for num, entry in entries.items()}
        active_val = usage.get(current)
        active_headroom = account_headroom(active_val if isinstance(active_val, dict) else None)

        escalate = bool(candidates) and (
            active_headroom is None
            or (100.0 - active_headroom) >= threshold - ESCALATION_MARGIN_PCT
        )
        if escalate:
            escalation_fetch = {current, *candidates}
            for num in tuple(escalation_fetch):
                entry = entries.get(num)
                val = usage.get(num)
                h = account_headroom(val if isinstance(val, dict) else None)
                if (
                    entry is not None
                    and entry.next_poll_at is not None
                    and now < entry.next_poll_at
                    and (entry.poll_interval_s or 0.0) > poll_policy.EXHAUSTED_INTERVAL_S
                    and h is not None
                    and h <= 0
                ):
                    escalation_fetch.remove(num)
            entries = self.switcher.usage_entries_by_account(
                fetch=escalation_fetch, now=now
            )
            usage = {num: entry.decision_value() for num, entry in entries.items()}

        headroom = _headroom_by_account(usage)
        return entries, usage, headroom

    def _perform(
        self,
        number: str,
        email: str,
        trigger: str,
        left: tuple[float | None, float],
    ) -> TickOutcome:
        if self.dry_run:
            current = self.switcher.current_account_number()
            current_email = self.switcher.account_email(current) if current else ""
            self._emit(
                SwitchEvent(
                    trigger=trigger,
                    from_ref=_ref(current, current_email) if current else None,
                    to_ref=_ref(number, email),
                    dry_run=True,
                )
            )
            return TickOutcome.SWITCHED

        with self._state_lock():
            state = self.read_state()
            if trigger in ("proactive", "consume-first") and self._in_cooldown(state):
                self._emit(NoSwitchEvent(reason="cooldown"))
                return TickOutcome.NO_ACTION

            result = self.switcher.switch_to(number)
            if not result or not result.get("switched"):
                self._emit(
                    NoSwitchEvent(
                        reason="already-active",
                        detail=(result or {}).get("reason", ""),
                    )
                )
                return TickOutcome.NO_ACTION

            state["schemaVersion"] = STATE_SCHEMA_VERSION
            state["lastSwitchAt"] = self.clock()
            state["lastSwitchTo"] = number
            state["lastSwitchFrom"] = (result.get("from") or {}).get("number")
            state["leftHeadroom"], recovery = left
            state["leftRecoveryAt"] = None if recovery == float("inf") else recovery
            state["leftTrigger"] = trigger
            atomic_write_json(self.state_path, state)

        self._emit(
            SwitchEvent(
                trigger=trigger,
                from_ref=result.get("from"),
                to_ref=result.get("to"),
                warnings=result.get("warnings", []),
            )
        )
        try:
            self.switcher.build_widget_payload(
                fetch=set(),
                now=self.clock(),
                auto_service_active=True,
                quarantined=state.get("quarantine") if isinstance(state.get("quarantine"), dict) else {},
            )
        except Exception:
            pass
        return TickOutcome.SWITCHED

    def _in_cooldown(self, state: dict) -> bool:
        last = state.get("lastSwitchAt")
        if not isinstance(last, (int, float)):
            return False
        return (self.clock() - float(last)) < self.settings.cooldown_seconds

    def _earliest_recovery(self, usage: dict[str, dict | str | None]) -> datetime | None:
        earliest: float | None = None
        now = self.clock()
        for value in usage.values():
            if not isinstance(value, dict):
                continue
            blocked = [
                resets_at
                for _, pct, resets_at in relevant_windows(value)
                if pct >= 100.0
            ]
            if not blocked:
                continue
            usable_at = limiting_reset_ts(value)
            if usable_at is None or usable_at <= now:
                return None
            if earliest is None or usable_at < earliest:
                earliest = usable_at
        if earliest is None:
            return None
        return datetime.fromtimestamp(earliest, tz=timezone.utc)

    def _emit(self, event: AutoSwitchEvent) -> None:
        self.on_event(event)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        self._wake.set()

    def _next_delay(self, outcome: TickOutcome) -> float:
        interval = self.settings.interval_seconds
        if outcome is TickOutcome.BLOCKED:
            if self._sleep_until_ts is not None:
                delay = self._sleep_until_ts - self.clock()
                return min(max(delay, interval), MAX_SLEEP_S)
            if self._blocked_wait_long:
                return max(interval, NO_RESET_FALLBACK_S)
        delay = interval * (0.9 + 0.2 * random.random())
        try:
            current = self.switcher.current_account_number()
            if current is not None:
                entry = self.switcher.usage_entries_by_account(fetch=set()).get(current)
                if entry is not None and entry.next_poll_at is not None:
                    due_in = entry.next_poll_at - self.clock()
                    return min(delay, max(due_in, poll_policy.URGENT_INTERVAL_S))
        except Exception:
            pass
        return delay

    def run_loop(self) -> int:
        while True:
            self._wake.clear()
            if self._stop.is_set():
                return 0
            outcome = self.tick()
            delay = self._next_delay(outcome)
            if delay > self.settings.interval_seconds * 1.5:
                until = datetime.now(timezone.utc) + timedelta(seconds=delay)
                self._emit(
                    SleepEvent(
                        seconds=delay,
                        until=until.isoformat(timespec="seconds").replace("+00:00", "Z"),
                    )
                )
            self._wake.wait(delay)
