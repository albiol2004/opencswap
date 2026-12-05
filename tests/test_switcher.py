"""Tests for OpenCodeAccountSwitcher slot management, sync, and switching."""

from __future__ import annotations

import time

import pytest

from opencswap import opencode_client
from opencswap.exceptions import AccountNotFoundError, ValidationError
from opencswap.switcher import OpenCodeAccountSwitcher


def _make_cred(cid: str, email: str, org_id: str, org_name: str, active: bool = False) -> dict:
    return {
        "id": cid,
        "integrationID": "opencode",
        "label": org_name,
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
                "orgID": org_id,
                "orgName": org_name,
            },
        },
    }


@pytest.fixture
def fake_opencode(monkeypatch):
    state = {
        "creds": [
            _make_cred("cred_1", "one@example.com", "wrk_1", "Org One", active=True),
            _make_cred("cred_2", "two@example.com", "wrk_2", "Org Two", active=False),
        ],
        "usage": {
            "at_cred_1": {
                "rolling": {"pct": 20.0, "percent": 20.0, "limited": False, "resetsAt": 0},
                "weekly": {"pct": 85.0, "percent": 85.0, "limited": False, "resetsAt": 0},
                "monthly": {"pct": 40.0, "percent": 40.0, "limited": False, "resetsAt": 0},
            },
            "at_cred_2": {
                "rolling": {"pct": 5.0, "percent": 5.0, "limited": False, "resetsAt": 0},
                "weekly": {"pct": 10.0, "percent": 10.0, "limited": False, "resetsAt": 0},
                "monthly": {"pct": 12.0, "percent": 12.0, "limited": False, "resetsAt": 0},
            },
        },
    }

    monkeypatch.setattr(opencode_client, "read_opencode_credentials", lambda: list(state["creds"]))

    def fake_activate(cid: str) -> None:
        found = False
        for c in state["creds"]:
            is_target = c["id"] == cid
            c["active"] = is_target
            if is_target:
                found = True
        if not found:
            raise AssertionError(f"missing {cid}")

    def fake_remove(cid: str) -> None:
        state["creds"] = [c for c in state["creds"] if c["id"] != cid]

    def fake_fetch(val: dict, **_kw) -> dict:
        return state["usage"][val["access"]]

    monkeypatch.setattr(opencode_client, "activate_credential", fake_activate)
    monkeypatch.setattr(opencode_client, "remove_credential", fake_remove)
    monkeypatch.setattr(opencode_client, "fetch_go_usage", fake_fetch)
    monkeypatch.setattr(opencode_client, "fetch_active_local_usage", lambda: None)
    return state


def test_sync_and_switch_rotation_and_best(tmp_path, fake_opencode, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    sw = OpenCodeAccountSwitcher(data_dir=tmp_path / "data")
    active, records = sw.list_records(sync=True)
    assert active == 1
    assert [r.email for r in records] == ["one@example.com", "two@example.com"]

    # Switch by best strategy -> picks slot 2 (12% vs 85%)
    res = sw.switch(strategy="best")
    assert res["switched"] is True
    assert res["to"]["number"] == 2
    assert sw.current_account_number() == "2"

    # Rotate back to 1
    res2 = sw.switch()
    assert res2["switched"] is True
    assert res2["to"]["number"] == 1


def test_alias_disable_swap_and_remove(tmp_path, fake_opencode):
    sw = OpenCodeAccountSwitcher(data_dir=tmp_path / "data")
    sw.sync_with_opencode()

    sw.set_alias("2", "work")
    assert sw.resolve_account("work").number == 2

    with pytest.raises(ValidationError):
        sw.set_alias("1", "123")

    sw.set_account_disabled("2", True)
    assert sw.switchable_account_numbers() == ["1"]

    sw.swap_slots("1", "2")
    assert sw.get_record(1).email == "two@example.com"
    assert sw.get_record(2).email == "one@example.com"

    sw.remove_account("1")
    with pytest.raises(AccountNotFoundError):
        sw.resolve_account("work")
    assert len(fake_opencode["creds"]) == 1
