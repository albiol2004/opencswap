"""Tests for UsageStore and adaptive poll policy."""

from __future__ import annotations

import time

from opencswap.models import USAGE_RELOGIN_REQUIRED
from opencswap.usage_store import UsageStore, due_candidate


def _usage(rolling: float, weekly: float, monthly: float) -> dict:
    return {
        "rolling": {"pct": rolling, "percent": rolling, "limited": False, "resetsAt": 0},
        "weekly": {"pct": weekly, "percent": weekly, "limited": False, "resetsAt": 0},
        "monthly": {"pct": monthly, "percent": monthly, "limited": False, "resetsAt": 0},
    }


def test_store_records_success_and_freshness(tmp_path):
    store = UsageStore(tmp_path)
    now = time.time()
    entry = store.record_success("1", _usage(10, 20, 30), is_active=True, threshold=90.0, now=now)
    assert entry.fresh(now + 10)
    assert not entry.fresh(now + 500)
    all_entries = store.read_all()
    assert "1" in all_entries
    assert all_entries["1"].decision_value()["weekly"]["pct"] == 20


def test_store_429_sets_backoff_and_due_candidate_skips(tmp_path):
    store = UsageStore(tmp_path)
    now = 1_000_000.0
    store.record_success("1", _usage(10, 10, 10), is_active=False, threshold=90.0, now=now - 800)
    store.record_error("2", "http-429", retry_after=120.0, now=now)
    entries = store.read_all()
    assert entries["2"].backoff_until >= now + 300.0
    assert due_candidate(["2", "1"], entries, now + 10) == "1"


def test_store_sentinel_and_clear(tmp_path):
    store = UsageStore(tmp_path)
    now = 1_000_000.0
    entry = store.record_sentinel("1", USAGE_RELOGIN_REQUIRED, now=now)
    assert entry.decision_value() == USAGE_RELOGIN_REQUIRED
    store.clear_sentinel("1")
    assert store.read_all()["1"].sentinel is None
