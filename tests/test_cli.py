"""Tests for the ocswap CLI commands."""

from __future__ import annotations

import json
import time

from opencswap import cli, opencode_client, systemd


def test_cli_list_config_and_login_start_poll(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENCSWAP_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    creds = [
        {
            "id": "cred_a",
            "integrationID": "opencode",
            "label": "Default",
            "active": True,
            "value": {
                "type": "oauth",
                "methodID": "device",
                "refresh": "rt_a",
                "access": "at_a",
                "expires": int((time.time() + 86400) * 1000),
                "metadata": {
                    "server": "https://opencode.ai/console",
                    "accountID": "acc_a",
                    "email": "alpha@example.com",
                    "orgID": "wrk_a",
                    "orgName": "Default",
                },
            },
        }
    ]
    monkeypatch.setattr(opencode_client, "read_opencode_credentials", lambda: list(creds))
    monkeypatch.setattr(
        opencode_client,
        "fetch_go_usage",
        lambda _v, **_kw: {
            "rolling": {"pct": 12.0, "percent": 12.0, "limited": False, "resetsAt": 0},
            "weekly": {"pct": 34.0, "percent": 34.0, "limited": False, "resetsAt": 0},
            "monthly": {"pct": 56.0, "percent": 56.0, "limited": False, "resetsAt": 0},
        },
    )
    monkeypatch.setattr(opencode_client, "fetch_active_local_usage", lambda: None)
    monkeypatch.setattr(systemd, "is_service_active", lambda: True)

    assert cli.main(["list", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["activeSlot"] == 1
    assert out["autoServiceActive"] is True
    assert out["accounts"][0]["weekly"]["percent"] == 34.0

    # Config set & get
    assert cli.main(["config", "set", "autoswitch.threshold", "85"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "get", "autoswitch.threshold", "--json"]) == 0
    cfg = json.loads(capsys.readouterr().out)
    assert cfg["value"] == 85.0

    # Non-interactive login start + poll (for widget)
    monkeypatch.setattr(
        opencode_client,
        "start_oauth_login",
        lambda **_kw: {
            "attemptID": "att_123",
            "url": "https://opencode.ai/auth/device?user_code=ABCD-EFGH",
            "instructions": "Enter code: ABCD-EFGH",
            "mode": "auto",
        },
    )
    assert cli.main(["login", "--start", "--json"]) == 0
    started = json.loads(capsys.readouterr().out)
    assert started["attemptID"] == "att_123"
    assert started["code"] == "ABCD-EFGH"

    def fake_poll(aid: str) -> dict:
        if len(creds) == 1:
            creds.append(
                {
                    "id": "cred_b",
                    "integrationID": "opencode",
                    "label": "Work",
                    "active": False,
                    "value": {
                        "type": "oauth",
                        "methodID": "device",
                        "refresh": "rt_b",
                        "access": "at_b",
                        "expires": int((time.time() + 86400) * 1000),
                        "metadata": {
                            "server": "https://opencode.ai/console",
                            "accountID": "acc_b",
                            "email": "beta@example.com",
                            "orgID": "wrk_b",
                            "orgName": "Work",
                        },
                    },
                }
            )
        return {"status": "complete"}

    monkeypatch.setattr(opencode_client, "poll_oauth_login", fake_poll)
    assert cli.main(["login", "--poll", "att_123", "--json"]) == 0
    polled = json.loads(capsys.readouterr().out)
    assert polled["status"] == "complete"
    assert polled["added"]["totalAccounts"] == 2
