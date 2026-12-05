"""Adaptive polling cadence policy for OpenCode usage queries."""

from __future__ import annotations

import random
from collections.abc import Callable

from opencswap.models import (
    account_headroom,
    binding_pct,
    parse_reset_ts,
    relevant_windows,
)

SERVE_TTL_S = 180.0
MIN_INTERVAL_S = 180.0
URGENT_INTERVAL_S = 60.0
ACTIVE_MAX_INTERVAL_S = 300.0
CANDIDATE_DEFAULT_INTERVAL_S = 300.0
CANDIDATE_MAX_INTERVAL_S = 600.0
EXHAUSTED_INTERVAL_S = 600.0
MOVEMENT_DELTA_PCT = 1.0
JITTER_FRAC = 0.1
EDGE_BACKOFF_S = 300.0
POST_429_MIN_INTERVAL_S = 360.0
RECENT_429_WINDOW_S = 3600.0
POST_429_BACKOFF_MULT = 1.5
POST_429_MAX_INTERVAL_S = 1800.0
ESCALATION_MARGIN_PCT = 15.0
RESET_SLACK_S = 60.0


def limiting_reset_ts(usage: dict | None) -> float | None:
    """Epoch when the last >=100% window resets."""
    latest: float | None = None
    for _, pct, resets_at in relevant_windows(usage):
        if pct < 100.0:
            continue
        ts = parse_reset_ts(resets_at)
        if ts is not None and (latest is None or ts > latest):
            latest = ts
    return latest


def earliest_future_reset_ts(usage: dict | None, now: float) -> float | None:
    """Epoch of the next relevant-window reset after ``now``."""
    earliest: float | None = None
    for _, _, resets_at in relevant_windows(usage):
        ts = parse_reset_ts(resets_at)
        if ts is not None and ts > now and (earliest is None or ts < earliest):
            earliest = ts
    return earliest


def plan_after_fetch(
    *,
    prev_interval_s: float | None,
    prev_usage: dict | None,
    new_usage: dict | None,
    is_active: bool,
    threshold: float,
    recent_429: bool,
    now: float,
    rng: Callable[[], float] = random.random,
) -> tuple[float, float]:
    """Compute ``(next_poll_at, interval_s)`` after a successful usage poll."""
    default = MIN_INTERVAL_S if is_active else CANDIDATE_DEFAULT_INTERVAL_S
    ceiling = ACTIVE_MAX_INTERVAL_S if is_active else CANDIDATE_MAX_INTERVAL_S
    base = prev_interval_s or default
    prev_pct = binding_pct(prev_usage)
    new_pct = binding_pct(new_usage)
    if prev_pct is None or new_pct is None:
        moving = False
        interval = default
    elif abs(new_pct - prev_pct) >= MOVEMENT_DELTA_PCT:
        moving = True
        interval = max(MIN_INTERVAL_S, base / 2)
    else:
        moving = False
        interval = min(ceiling, max(MIN_INTERVAL_S, base * 1.5))

    if (
        is_active
        and moving
        and not recent_429
        and new_pct is not None
        and new_pct >= threshold - ESCALATION_MARGIN_PCT
    ):
        interval = URGENT_INTERVAL_S

    if recent_429:
        increased = max(base * POST_429_BACKOFF_MULT, POST_429_MIN_INTERVAL_S)
        interval = min(POST_429_MAX_INTERVAL_S, max(interval, increased))

    headroom = account_headroom(new_usage)
    if headroom is not None and headroom <= 0:
        interval = max(interval, EXHAUSTED_INTERVAL_S)

    next_poll = now + interval * (1.0 + JITTER_FRAC * (2.0 * rng() - 1.0))
    if headroom is not None and headroom <= 0:
        reset_ts = limiting_reset_ts(new_usage)
        if reset_ts is not None and reset_ts > now:
            next_poll = min(next_poll, reset_ts + RESET_SLACK_S)
    else:
        reset_ts = earliest_future_reset_ts(new_usage, now)
        if reset_ts is not None:
            next_poll = min(next_poll, reset_ts + RESET_SLACK_S)
    return next_poll, interval
