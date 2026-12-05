"""OpenCode server, SQLite credential store, and upstream Console API client."""

from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from opencswap.exceptions import CredentialError, LoginError, SwitchError
from opencswap.models import ms_to_iso
from opencswap.paths import (
    get_opencode_db_path,
    get_opencode_service_json_path,
)

DEFAULT_SERVER = "https://opencode.ai/console"
OAUTH_CLIENT_ID = "opencode-cli"
USER_AGENT = "opencode/2.4.5"


@dataclass
class FetchError(Exception):
    """Structured usage-fetch failure."""

    kind: str  # "http-401", "http-403", "http-429", "timeout", "network", "no-go-plan", "bad-response"
    message: str
    retry_after: float | None = None

    def __str__(self) -> str:
        return self.message


def find_opencode_bin() -> str | None:
    """Locate the ``opencode`` CLI binary."""
    env = os.environ.get("OPENCODE_BIN")
    if env and os.path.isfile(env) and os.access(env, os.X_OK):
        return env
    found = shutil.which("opencode")
    if found:
        return found
    for candidate in (
        os.path.expanduser("~/.opencode/bin/opencode"),
        "/usr/local/bin/opencode",
        "/usr/bin/opencode",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _service_config() -> tuple[str, dict[str, str]] | None:
    """Return ``(base_url, auth_headers)`` for the local ``opencode serve`` API."""
    path = get_opencode_service_json_path()
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(cfg, dict):
        return None
    host = cfg.get("hostname") or "127.0.0.1"
    port = cfg.get("port") or 4096
    headers: dict[str, str] = {"Accept": "application/json"}
    pw = cfg.get("password")
    if isinstance(pw, str) and pw:
        token = base64.b64encode(f"opencode:{pw}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    return f"http://{host}:{port}", headers


def local_api_request(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    """Perform an HTTP request against the local OpenCode background server."""
    cfg = _service_config()
    if cfg is None:
        raise RuntimeError("OpenCode service.json not found")
    base_url, headers = cfg
    req_headers = dict(headers)
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=body,
        headers=req_headers,
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace").strip()
        try:
            parsed = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            parsed = raw
        return exc.code, parsed


def local_server_reachable() -> bool:
    """Return True if the local OpenCode server responds."""
    try:
        status, _ = local_api_request("GET", "/api/integration/opencode", timeout=2.5)
        return status == 200
    except Exception:
        return False


def read_opencode_credentials() -> list[dict[str, Any]]:
    """Read stored ``opencode`` integration credentials from OpenCode.

    Reads ``opencode.db`` directly in read-only mode when present, falling back
    to ``opencode auth export OpenCode``.
    """
    db_path = get_opencode_db_path()
    if db_path.is_file():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
            try:
                rows = conn.execute(
                    """
                    SELECT id, integration_id, label, value, active, time_created
                    FROM credential
                    WHERE integration_id = 'opencode'
                    ORDER BY time_created ASC, id ASC
                    """
                ).fetchall()
            finally:
                conn.close()
            out: list[dict[str, Any]] = []
            for cred_id, integ_id, label, raw_val, active, _created in rows:
                try:
                    val = json.loads(raw_val) if isinstance(raw_val, str) else {}
                except json.JSONDecodeError:
                    val = {}
                out.append(
                    {
                        "id": cred_id,
                        "integrationID": integ_id,
                        "label": label or "Default",
                        "active": bool(active),
                        "value": val if isinstance(val, dict) else {},
                    }
                )
            return out
        except sqlite3.Error:
            pass

    exe = find_opencode_bin()
    if not exe:
        return []
    try:
        proc = subprocess.run(
            [exe, "auth", "export", "OpenCode"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
    except Exception:
        pass
    return []


def update_opencode_db_credential(cred_id: str, new_value: dict[str, Any]) -> bool:
    """Persist refreshed OAuth tokens into ``opencode.db`` if the row exists."""
    db_path = get_opencode_db_path()
    if not db_path.is_file():
        return False
    now_ms = int(time.time() * 1000)
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            cur = conn.execute(
                "UPDATE credential SET value = ?, time_updated = ? WHERE id = ? AND integration_id = 'opencode'",
                (json.dumps(new_value, separators=(",", ":")), now_ms, cred_id),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def activate_credential(cred_id: str) -> None:
    """Activate ``cred_id`` as the active OpenCode account."""
    try:
        status, body = local_api_request(
            "POST", f"/api/credential/{cred_id}/activate", timeout=5.0
        )
        if 200 <= status < 300:
            return
        if status == 404:
            raise SwitchError(f"Credential '{cred_id}' not found in OpenCode")
    except SwitchError:
        raise
    except Exception:
        pass

    exe = find_opencode_bin()
    if exe:
        proc = subprocess.run(
            [exe, "auth", "switch", "opencode", cred_id],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0:
            return
        msg = (proc.stderr or proc.stdout).strip()
        if msg:
            raise SwitchError(f"OpenCode switch failed: {msg}")

    db_path = get_opencode_db_path()
    if not db_path.is_file():
        raise SwitchError("Cannot switch: OpenCode server and opencode.db unavailable")
    now_ms = int(time.time() * 1000)
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            row = conn.execute(
                "SELECT id FROM credential WHERE id = ? AND integration_id = 'opencode'",
                (cred_id,),
            ).fetchone()
            if row is None:
                raise SwitchError(f"Credential '{cred_id}' not found in opencode.db")
            conn.execute(
                "UPDATE credential SET active = 0, time_updated = ? WHERE integration_id = 'opencode'",
                (now_ms,),
            )
            conn.execute(
                "UPDATE credential SET active = 1, time_updated = ? WHERE id = ?",
                (now_ms, cred_id),
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise SwitchError(f"Failed to activate credential in opencode.db: {exc}") from exc


def import_credential_entry(entry: dict[str, Any]) -> None:
    """Restore/import a credential entry exported by ``opencode auth export``."""
    exe = find_opencode_bin()
    if not exe:
        raise CredentialError("opencode executable not found for credential import")
    proc = subprocess.run(
        [exe, "auth", "import"],
        input=json.dumps([entry]),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise CredentialError(f"Failed to import credential into OpenCode: {detail}")


def remove_credential(cred_id: str) -> None:
    """Remove a credential from OpenCode."""
    try:
        status, _ = local_api_request("DELETE", f"/api/credential/{cred_id}", timeout=5.0)
        if 200 <= status < 300 or status == 404:
            return
    except Exception:
        pass

    exe = find_opencode_bin()
    if exe:
        proc = subprocess.run(
            [exe, "auth", "logout", "opencode", cred_id],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode == 0:
            return

    db_path = get_opencode_db_path()
    if db_path.is_file():
        try:
            conn = sqlite3.connect(str(db_path), timeout=5.0)
            try:
                conn.execute(
                    "DELETE FROM credential WHERE id = ? AND integration_id = 'opencode'",
                    (cred_id,),
                )
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise CredentialError(f"Failed to remove credential: {exc}") from exc


def update_credential_label(cred_id: str, label: str) -> None:
    """Rename a credential's label in OpenCode."""
    try:
        status, _ = local_api_request(
            "PATCH", f"/api/credential/{cred_id}", {"label": label}, timeout=5.0
        )
        if 200 <= status < 300:
            return
    except Exception:
        pass
    db_path = get_opencode_db_path()
    if db_path.is_file():
        try:
            conn = sqlite3.connect(str(db_path), timeout=5.0)
            try:
                conn.execute(
                    "UPDATE credential SET label = ?, time_updated = ? WHERE id = ?",
                    (label, int(time.time() * 1000), cred_id),
                )
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error:
            pass


def start_oauth_login(
    *, label: str | None = None, server: str = DEFAULT_SERVER
) -> dict[str, Any]:
    """Start an OpenCode OAuth device login attempt via ``opencode serve``."""
    payload: dict[str, Any] = {
        "methodID": "device",
        "answer": {"server": server},
    }
    if label:
        payload["label"] = label
    try:
        status, body = local_api_request(
            "POST", "/api/integration/opencode/connect/oauth", payload, timeout=15.0
        )
    except Exception as exc:
        raise LoginError(
            f"Could not reach local OpenCode server to start login: {exc}. "
            "Ensure opencode-serve.service is running or run 'opencode auth login opencode'."
        ) from exc

    if status < 200 or status >= 300 or not isinstance(body, dict):
        raise LoginError(f"OpenCode rejected OAuth start (HTTP {status}): {body}")
    data = body.get("data")
    if not isinstance(data, dict) or not data.get("attemptID"):
        raise LoginError(f"Unexpected OAuth start payload: {body}")
    return data


def poll_oauth_login(attempt_id: str) -> dict[str, Any]:
    """Poll the status of an OpenCode OAuth device login attempt."""
    try:
        status, body = local_api_request(
            "GET",
            f"/api/integration/opencode/connect/oauth/{attempt_id}",
            timeout=10.0,
        )
    except Exception as exc:
        raise LoginError(f"Failed to poll OAuth login status: {exc}") from exc
    if status == 404:
        return {"status": "failed", "message": "OAuth attempt not found or expired"}
    if status < 200 or status >= 300 or not isinstance(body, dict):
        raise LoginError(f"OAuth poll error (HTTP {status}): {body}")
    data = body.get("data")
    if not isinstance(data, dict):
        raise LoginError(f"Unexpected OAuth poll payload: {body}")
    return data


def cancel_oauth_login(attempt_id: str) -> None:
    """Cancel an in-flight OpenCode OAuth login attempt."""
    try:
        local_api_request(
            "DELETE",
            f"/api/integration/opencode/connect/oauth/{attempt_id}",
            timeout=5.0,
        )
    except Exception:
        pass


def connect_api_key(api_key: str, *, label: str | None = None) -> None:
    """Connect an OpenCode Console API key via ``opencode serve``."""
    payload: dict[str, Any] = {"key": api_key.strip()}
    if label:
        payload["label"] = label
    try:
        status, body = local_api_request(
            "POST", "/api/integration/opencode/connect/key", payload, timeout=15.0
        )
    except Exception as exc:
        raise LoginError(
            f"Could not connect API key via local OpenCode server: {exc}"
        ) from exc
    if status < 200 or status >= 300:
        raise LoginError(f"OpenCode rejected API key (HTTP {status}): {body}")


def refresh_oauth_token(cred_value: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Refresh an OpenCode Console OAuth token via ``/auth/device/token``.

    Returns ``(updated_value, error_kind)`` where ``error_kind`` is ``None`` on
    success, ``"invalid_grant"`` for dead refresh tokens, or ``"transient"``.
    """
    refresh_token = cred_value.get("refresh")
    if not isinstance(refresh_token, str) or not refresh_token:
        return None, "invalid_grant"
    meta = cred_value.get("metadata") if isinstance(cred_value.get("metadata"), dict) else {}
    server = str(meta.get("server") or DEFAULT_SERVER).rstrip("/")
    url = f"{server}/auth/device/token"
    body = json.dumps(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": OAUTH_CLIENT_ID,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            err_obj = json.loads(raw)
        except json.JSONDecodeError:
            err_obj = {}
        if exc.code in (400, 401) and (
            err_obj.get("error") == "invalid_grant"
            or "invalid_grant" in raw.lower()
        ):
            return None, "invalid_grant"
        return None, f"http-{exc.code}"
    except Exception:
        return None, "transient"

    access = data.get("access_token")
    new_refresh = data.get("refresh_token") or refresh_token
    expires_in = data.get("expires_in") or 3600
    if not isinstance(access, str) or not access:
        return None, "transient"

    updated = dict(cred_value)
    updated["access"] = access
    updated["refresh"] = new_refresh
    updated["expires"] = int((time.time() + float(expires_in)) * 1000)
    new_meta = dict(meta)
    org_id = data.get("org_id")
    if isinstance(org_id, str) and org_id:
        if new_meta.get("orgID") != org_id:
            new_meta["orgID"] = org_id
            new_meta["orgName"] = org_id
    updated["metadata"] = new_meta
    return updated, None


def _normalize_window(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"pct": 0.0, "percent": 0.0, "limited": False, "resetsAt": 0, "resets_at": None}
    pct = max(0.0, min(100.0, float(raw.get("percent", 0.0) or 0.0)))
    limited = bool(raw.get("limited", False)) or raw.get("status") == "rate-limited"
    resets_raw = raw.get("resetsAt", 0)
    resets_ms = 0
    if isinstance(resets_raw, (int, float)):
        resets_ms = int(resets_raw)
    elif isinstance(resets_raw, str) and resets_raw:
        from opencswap.models import parse_reset_ts

        ts = parse_reset_ts(resets_raw)
        resets_ms = int(ts * 1000) if ts else 0
    return {
        "pct": pct,
        "percent": pct,
        "limited": limited,
        "resetsAt": resets_ms,
        "resets_at": ms_to_iso(resets_ms),
    }


def fetch_active_local_usage() -> dict[str, Any] | None:
    """Fallback query to local ``opencode serve`` ``/api/experimental/usage/limits``."""
    try:
        status, body = local_api_request(
            "GET", "/api/experimental/usage/limits", timeout=15.0
        )
    except Exception:
        return None
    if status != 200 or not isinstance(body, dict):
        return None
    data = body.get("data")
    if not isinstance(data, dict):
        return None
    go = data.get("go")
    if not isinstance(go, dict) or not go:
        return None
    return {
        "rolling": _normalize_window(go.get("rolling")),
        "weekly": _normalize_window(go.get("weekly")),
        "monthly": _normalize_window(go.get("monthly")),
    }


def fetch_go_usage(cred_value: dict[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
    """Query OpenCode Go allowance windows directly for any credential."""
    ctype = cred_value.get("type")
    token = cred_value.get("access") if ctype == "oauth" else cred_value.get("key")
    if not isinstance(token, str) or not token:
        raise FetchError("http-401", "Missing access token")

    meta = cred_value.get("metadata") if isinstance(cred_value.get("metadata"), dict) else {}
    server = str(meta.get("server") or DEFAULT_SERVER).rstrip("/")
    parsed = urlparse(server)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else "https://opencode.ai"
    url = f"{origin}/zen/go/v1/usage"

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    org_id = meta.get("orgID")
    if isinstance(org_id, str) and org_id:
        headers["x-opencode-org-id"] = org_id

    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise FetchError("http-401", "OpenCode token unauthorized (HTTP 401)") from exc
        if exc.code == 403:
            raise FetchError("no-go-plan", "OpenCode Go plan unavailable (HTTP 403)") from exc
        if exc.code == 429:
            ra_hdr = exc.headers.get("Retry-After") if exc.headers else None
            ra: float | None = None
            if ra_hdr:
                try:
                    ra = float(ra_hdr)
                except ValueError:
                    ra = None
            raise FetchError("http-429", "Rate limited by OpenCode usage endpoint", retry_after=ra) from exc
        raise FetchError(f"http-{exc.code}", f"Usage endpoint returned HTTP {exc.code}") from exc
    except TimeoutError as exc:
        raise FetchError("timeout", "OpenCode usage request timed out") from exc
    except Exception as exc:
        raise FetchError("network", f"Usage request failed: {exc}") from exc

    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        raise FetchError("bad-response", "Unexpected usage payload from OpenCode")

    return {
        "rolling": _normalize_window(usage.get("rolling")),
        "weekly": _normalize_window(usage.get("weekly")),
        "monthly": _normalize_window(usage.get("monthly")),
    }
