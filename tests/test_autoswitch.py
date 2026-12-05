"""Tests for AutoSwitchEngine threshold, hysteresis, cooldown, anti-flap, and consume-first."""

from __future__ import annotations

import time

from opencswap import opencode_client
from opencswap.autoswitch import AutoSwitchEngine, TickOutcome
from opencswap.settings import AutoSwitchSettings
from opencswap.switcher import OpenCodeAccountSwitcher


def _cred(cid: str, email: str, active: bool) -> dict:
    return {
        "id": cid,
        "integrationID": "opencode",
        "label": email,
        "active": active,
        "value": {
            "type": "oauth",
            "methodID": "device",
            "refresh": f"rt_{cid}",
            "access": f"at_{cid}",
            "expires": int((time.time() + 86400) * 1000),
            "metadata": {
                "server": "https://opencode.ai/console",
                "accountID": f"acc_{cid}",
                "email": email,
                "orgID": f"wrk_{cid}",
                "orgName": "Default",
            },
        },
    }


def _setup_env(tmp_path, monkeypatch, usage_map):
    creds = [
        _cred("c1", "a1@example.com", True),
        _cred("c2", "a2@example.com", False),
    ]
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(opencode_client, "read_opencode_credentials", lambda: list(creds))

    def activate(cid: str) -> None:
        for c in creds:
            c["active"] = c["id"] == cid

    monkeypatch.setattr(opencode_client, "activate_credential", activate)
    monkeypatch.setattr(opencode_client, "fetch_go_usage", lambda val, **_kw: usage_map[val["access"]])
    monkeypatch.setattr(opencode_client, "fetch_active_local_usage", lambda: None)
    return OpenCodeAccountSwitcher(data_dir=tmp_path / "data"), creds


def test_proactive_switch_and_cooldown(tmp_path, monkeypatch):
    now = [1_000_000.0]
    usage_map = {
        "at_c1": {
            "rolling": {"pct": 20.0, "percent": 20.0, "limited": False, "resetsAt": 0},
            "weekly": {"pct": 92.0, "percent": 92.0, "limited": False, "resetsAt": 0},
            "monthly": {"pct": 30.0, "percent": 30.0, "limited": False, "resetsAt": 0},
        },
        "at_c2": {
            "rolling": {"pct": 10.0, "percent": 10.0, "limited": False, "resetsAt": 0},
            "weekly": {"pct": 15.0, "percent": 15.0, "limited": False, "resetsAt": 0},
            "monthly": {"pct": 12.0, "percent": 12.0, "limited": False, "resetsAt": 0},
        },
    }
    sw, _ = _setup_env(tmp_path, monkeypatch, usage_map)
    events = []
    engine = AutoSwitchEngine(
        sw,
        AutoSwitchSettings(threshold=90.0, hysteresis_pct=10.0, cooldown_seconds=400.0),
        events.append,
        clock=lambda: now[0],
    )

    assert engine.tick() == TickOutcome.SWITCHED
    assert sw.current_account_number() == "2"
    assert any(e.kind == "switch" and e.trigger == "proactive" for e in events)

    # Make slot 2 hit 92% after candidate poll window (340s) but still within 400s cooldown
    now[0] += 340.0
    usage_map["at_c2"]["weekly"] = {"pct": 92.0, "percent": 92.0, "limited": False, "resetsAt": 0}
    usage_map["at_c1"]["weekly"] = {"pct": 10.0, "percent": 10.0, "limited": False, "resetsAt": 0}
    events.clear()
    assert engine.tick() == TickOutcome.NO_ACTION
    assert any(e.kind == "no-switch" and e.reason == "cooldown" for e in events)


def test_at_limit_escapes_cooldown_and_hysteresis(tmp_path, monkeypatch):
    now = [1_000_000.0]
    usage_map = {
        "at_c1": {
            "rolling": {"pct": 100.0, "percent": 100.0, "limited": True, "resetsAt": int((now[0] + 3600) * 1000)},
            "weekly": {"pct": 50.0, "percent": 50.0, "limited": False, "resetsAt": 0},
            "monthly": {"pct": 20.0, "percent": 20.0, "limited": False, "resetsAt": 0},
        },
        "at_c2": {
            "rolling": {"pct": 10.0, "percent": 10.0, "limited": False, "resetsAt": 0},
            "weekly": {"pct": 95.0, "percent": 95.0, "limited": False, "resetsAt": 0},
            "monthly": {"pct": 20.0, "percent": 20.0, "limited": False, "resetsAt": 0},
        },
    }
    sw, _ = _setup_env(tmp_path, monkeypatch, usage_map)
    events = []
    engine = AutoSwitchEngine(
        sw,
        AutoSwitchSettings(threshold=90.0, hysteresis_pct=10.0, cooldown_seconds=300.0),
        events.append,
        clock=lambda: now[0],
    )
    assert engine.tick() == TickOutcome.SWITCHED
    assert sw.current_account_number() == "2"
    assert any(e.kind == "switch" and e.trigger == "at-limit" for e in events)


def test_consume_first_picks_sooner_weekly_reset(tmp_path, monkeypatch):
    now = [1_000_000.0]
    usage_map = {
        "at_c1": {
            "rolling": {"pct": 10.0, "percent": 10.0, "limited": False, "resetsAt": 0},
            "weekly": {"pct": 20.0, "percent": 20.0, "limited": False, "resetsAt": int((now[0] + 5 * 86400) * 1000)},
            "monthly": {"pct": 10.0, "percent": 10.0, "limited": False, "resetsAt": 0},
        },
        "at_c2": {
            "rolling": {"pct": 10.0, "percent": 10.0, "limited": False, "resetsAt": 0},
            "weekly": {"pct": 20.0, "percent": 20.0, "limited": False, "resetsAt": int((now[0] + 1 * 86400) * 1000)},
            "monthly": {"pct": 10.0, "percent": 10.0, "limited": False, "resetsAt": 0},
        },
    }
    sw, _ = _setup_env(tmp_path, monkeypatch, usage_map)
    events = []
    engine = AutoSwitchEngine(
        sw,
        AutoSwitchSettings(strategy="consume-first"),
        events.append,
        clock=lambda: now[0],
    )
    assert engine.tick() == TickOutcome.SWITCHED
    assert sw.current_account_number() == "2"
    assert any(e.kind == "switch" and e.trigger == "consume-first" for e in events)
