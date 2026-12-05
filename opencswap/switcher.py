"""Core account switcher and usage collector for OpenCode."""

from __future__ import annotations

import json
import os
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from opencswap import opencode_client, poll_policy
from opencswap.exceptions import (
    AccountNotFoundError,
    CredentialError,
    SwitchError,
    ValidationError,
)
from opencswap.fsutil import FileLock, atomic_write_json, ensure_private_dir
from opencswap.models import (
    SCHEMA_VERSION,
    USAGE_API_KEY,
    USAGE_NO_CREDENTIALS,
    USAGE_NO_GO_PLAN,
    USAGE_RELOGIN_REQUIRED,
    AccountRecord,
    account_headroom,
    binding_pct,
    credential_fingerprint,
    fresh_reset_strings,
    get_timestamp,
    normalize_alias,
)
from opencswap.opencode_client import FetchError
from opencswap.paths import get_data_dir, get_widget_cache_path
from opencswap.settings import load_settings
from opencswap.usage_store import UsageEntry, UsageStore

FRESHEN_BUFFER_MS = 10 * 60 * 1000
SEQUENCE_FILENAME = "sequence.json"


def _account_ref(rec: AccountRecord | None) -> dict[str, Any] | None:
    if rec is None:
        return None
    return {
        "number": rec.number,
        "credentialId": rec.credential_id,
        "email": rec.email,
        "label": rec.label,
        "alias": rec.alias,
        "orgName": rec.org_name,
    }


def _usage_to_json(usage: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("rolling", "weekly", "monthly"):
        w = usage.get(key)
        if not isinstance(w, dict):
            continue
        item: dict[str, Any] = {
            "percent": round(float(w.get("percent", w.get("pct", 0.0))), 2),
            "limited": bool(w.get("limited", False)),
            "resetsAt": int(w.get("resetsAt", 0) or 0),
        }
        if w.get("resets_at"):
            item["resetsAtIso"] = w["resets_at"]
        cell = fresh_reset_strings(w)
        if cell:
            item["countdown"], item["clock"] = cell
        out[key] = item
    return out


class OpenCodeAccountSwitcher:
    """Manages OpenCode account slots, credentials, switching, and usage."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = (data_dir or get_data_dir()).expanduser()
        ensure_private_dir(self.data_dir)
        self.credentials_dir = self.data_dir / "credentials"
        ensure_private_dir(self.credentials_dir)
        self.sequence_file = self.data_dir / SEQUENCE_FILENAME
        self.lock_file = self.data_dir / ".lock"
        self.store = UsageStore(self.data_dir)
        self._threshold_override: float | None = None

    def set_poll_policy_inputs(self, threshold: float) -> None:
        self._threshold_override = threshold

    def _effective_threshold(self) -> float:
        if self._threshold_override is not None:
            return self._threshold_override
        return load_settings(self.data_dir).threshold

    # -- sequence & backup I/O -----------------------------------------------

    def _read_sequence_unlocked(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.sequence_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {
                "schemaVersion": SCHEMA_VERSION,
                "activeAccountNumber": None,
                "lastUpdated": get_timestamp(),
                "sequence": [],
                "accounts": {},
            }
        if not isinstance(raw, dict):
            return {
                "schemaVersion": SCHEMA_VERSION,
                "activeAccountNumber": None,
                "lastUpdated": get_timestamp(),
                "sequence": [],
                "accounts": {},
            }
        raw.setdefault("sequence", [])
        raw.setdefault("accounts", {})
        return raw

    def _write_sequence_unlocked(self, data: dict[str, Any]) -> None:
        data["schemaVersion"] = SCHEMA_VERSION
        data["lastUpdated"] = get_timestamp()
        atomic_write_json(self.sequence_file, data)

    def _cred_backup_path(self, slot: str | int) -> Path:
        return self.credentials_dir / f"{slot}.json"

    def _write_cred_backup_unlocked(self, slot: str | int, entry: dict[str, Any]) -> None:
        atomic_write_json(self._cred_backup_path(slot), entry)

    def _read_cred_backup(self, slot: str | int) -> dict[str, Any] | None:
        try:
            raw = json.loads(self._cred_backup_path(slot).read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else None
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None

    # -- sync with OpenCode --------------------------------------------------

    def sync_with_opencode(self) -> dict[str, Any]:
        """Discover any OpenCode credentials and synchronize slot metadata/backups."""
        live_creds = opencode_client.read_opencode_credentials()
        with FileLock(self.lock_file):
            seq = self._read_sequence_unlocked()
            accounts_raw: dict[str, dict] = seq["accounts"]
            order: list[int] = [int(n) for n in seq.get("sequence", []) if str(n) in accounts_raw]
            for k in sorted(accounts_raw, key=lambda x: int(x)):
                if int(k) not in order:
                    order.append(int(k))

            changed = False
            by_cred_id: dict[str, str] = {}
            by_acc_org: dict[tuple[str, str], str] = {}
            by_email_org: dict[tuple[str, str], str] = {}

            for slot_str, row in accounts_raw.items():
                cid = row.get("credentialId") or ""
                if cid:
                    by_cred_id[cid] = slot_str
                aid = row.get("accountId") or ""
                oid = row.get("orgId") or ""
                email = (row.get("email") or "").lower()
                if aid:
                    by_acc_org[(aid, oid)] = slot_str
                if email:
                    by_email_org[(email, oid)] = slot_str

            active_slot: int | None = None

            for entry in live_creds:
                cid = str(entry.get("id") or "")
                if not cid:
                    continue
                val = entry.get("value") if isinstance(entry.get("value"), dict) else {}
                meta = val.get("metadata") if isinstance(val.get("metadata"), dict) else {}
                ctype = val.get("type")
                kind = "oauth" if ctype == "oauth" else "api_key"
                email = str(meta.get("email") or "")
                account_id = str(meta.get("accountID") or "")
                org_id = str(meta.get("orgID") or "")
                org_name = str(meta.get("orgName") or "")
                server = str(meta.get("server") or opencode_client.DEFAULT_SERVER)
                label = str(entry.get("label") or org_name or email or "Default")

                matched_slot = by_cred_id.get(cid)
                if matched_slot is None and account_id:
                    matched_slot = by_acc_org.get((account_id, org_id))
                if matched_slot is None and email:
                    matched_slot = by_email_org.get((email.lower(), org_id))

                if matched_slot is None:
                    next_num = max(order, default=0) + 1
                    matched_slot = str(next_num)
                    order.append(next_num)
                    rec = AccountRecord(
                        number=next_num,
                        credential_id=cid,
                        email=email,
                        label=label,
                        account_id=account_id,
                        org_id=org_id,
                        org_name=org_name,
                        server=server,
                        kind=kind,
                        added=get_timestamp(),
                    )
                    accounts_raw[matched_slot] = rec.to_dict()
                    by_cred_id[cid] = matched_slot
                    changed = True
                else:
                    existing = AccountRecord.from_dict(int(matched_slot), accounts_raw[matched_slot])
                    updated = AccountRecord(
                        number=existing.number,
                        credential_id=cid,
                        email=email or existing.email,
                        label=label or existing.label,
                        account_id=account_id or existing.account_id,
                        org_id=org_id or existing.org_id,
                        org_name=org_name or existing.org_name,
                        server=server or existing.server,
                        kind=kind,
                        alias=existing.alias,
                        disabled=existing.disabled,
                        added=existing.added or get_timestamp(),
                    )
                    new_dict = updated.to_dict()
                    if new_dict != accounts_raw[matched_slot]:
                        accounts_raw[matched_slot] = new_dict
                        changed = True

                # Keep backup fresh if credential payload changed
                existing_backup = self._read_cred_backup(matched_slot)
                if existing_backup is None or existing_backup.get("value") != val or existing_backup.get("id") != cid:
                    self._write_cred_backup_unlocked(matched_slot, entry)

                if entry.get("active"):
                    active_slot = int(matched_slot)

            if active_slot is not None and seq.get("activeAccountNumber") != active_slot:
                seq["activeAccountNumber"] = active_slot
                changed = True

            if seq.get("sequence") != order:
                seq["sequence"] = order
                changed = True

            if changed or not self.sequence_file.exists():
                self._write_sequence_unlocked(seq)
            return seq

    # -- reading accounts ----------------------------------------------------

    def list_records(self, *, sync: bool = True) -> tuple[int | None, list[AccountRecord]]:
        seq = self.sync_with_opencode() if sync else self._read_sequence_unlocked()
        active_num = seq.get("activeAccountNumber")
        accounts_raw = seq.get("accounts") or {}
        order = seq.get("sequence") or []
        records: list[AccountRecord] = []
        seen: set[int] = set()
        for n in order:
            key = str(n)
            if key in accounts_raw:
                records.append(AccountRecord.from_dict(int(n), accounts_raw[key]))
                seen.add(int(n))
        for k in sorted(accounts_raw, key=lambda x: int(x)):
            num = int(k)
            if num not in seen:
                records.append(AccountRecord.from_dict(num, accounts_raw[k]))
        return (int(active_num) if active_num is not None else None), records

    def current_account_number(self) -> str | None:
        active_num, records = self.list_records(sync=True)
        if active_num is None:
            return None
        for rec in records:
            if rec.number == active_num:
                return str(active_num)
        return None

    def get_record(self, slot: str | int, *, sync: bool = False) -> AccountRecord | None:
        _, records = self.list_records(sync=sync)
        target = int(slot)
        for rec in records:
            if rec.number == target:
                return rec
        return None

    def account_email(self, slot: str | int) -> str:
        rec = self.get_record(slot, sync=False)
        return rec.email if rec else ""

    def account_kind_for(self, slot: str | int) -> str:
        rec = self.get_record(slot, sync=False)
        return rec.kind if rec else "oauth"

    def switchable_account_numbers(self) -> list[str]:
        _, records = self.list_records(sync=False)
        return [str(r.number) for r in records if not r.disabled]

    def resolve_account(self, identifier: str | int) -> AccountRecord:
        """Resolve a slot number, alias, credential ID, email, or label."""
        raw = str(identifier).strip()
        if not raw:
            raise AccountNotFoundError("Account identifier cannot be empty")
        _, records = self.list_records(sync=True)
        if not records:
            raise AccountNotFoundError("No OpenCode accounts are configured")

        if raw.isdigit():
            num = int(raw)
            for rec in records:
                if rec.number == num:
                    return rec
            raise AccountNotFoundError(f"Account #{num} not found")

        low = raw.lower()
        for rec in records:
            if rec.alias and rec.alias.lower() == low:
                return rec

        for rec in records:
            if rec.credential_id == raw:
                return rec

        email_matches = [r for r in records if r.email and r.email.lower() == low]
        if len(email_matches) == 1:
            return email_matches[0]
        if len(email_matches) > 1:
            slots = ", ".join(f"#{r.number} ({r.display_tag})" for r in email_matches)
            raise ValidationError(
                f"Multiple accounts share email '{raw}': {slots}. Specify a slot number or alias."
            )

        label_matches = [r for r in records if r.label and r.label.lower() == low]
        if len(label_matches) == 1:
            return label_matches[0]
        if len(label_matches) > 1:
            slots = ", ".join(f"#{r.number} ({r.email or r.credential_id})" for r in label_matches)
            raise ValidationError(
                f"Multiple accounts share label '{raw}': {slots}. Specify a slot number or alias."
            )

        raise AccountNotFoundError(f"Account '{raw}' not found")

    # -- credentials & token freshening --------------------------------------

    def read_account_entry(self, slot: str | int) -> dict[str, Any] | None:
        rec = self.get_record(slot, sync=False)
        if rec is None:
            return None
        live = opencode_client.read_opencode_credentials()
        for item in live:
            if item.get("id") == rec.credential_id:
                return item
        return self._read_cred_backup(rec.number)

    def read_account_credentials(self, slot: str | int) -> dict[str, Any] | None:
        entry = self.read_account_entry(slot)
        if not entry:
            return None
        val = entry.get("value")
        return val if isinstance(val, dict) else None

    def credential_fingerprint_for(self, slot: str | int) -> str | None:
        return credential_fingerprint(self.read_account_credentials(slot))

    def _persist_refreshed_value(self, rec: AccountRecord, updated_val: dict[str, Any]) -> None:
        with FileLock(self.lock_file):
            backup = self._read_cred_backup(rec.number) or {
                "id": rec.credential_id,
                "integrationID": "opencode",
                "label": rec.label,
                "active": False,
                "value": updated_val,
            }
            backup["value"] = updated_val
            self._write_cred_backup_unlocked(rec.number, backup)
        opencode_client.update_opencode_db_credential(rec.credential_id, updated_val)

    def freshen_slot(self, slot: str | int, *, now_ms: float | None = None) -> str:
        """Refresh an account's OAuth token if expired or expiring soon.

        Returns ``"ok"``, ``"invalid_grant"``, or ``"transient"``.
        """
        rec = self.get_record(slot, sync=False)
        if rec is None:
            return "transient"
        if rec.kind == "api_key":
            return "ok"
        cred_val = self.read_account_credentials(rec.number)
        if not cred_val:
            return "invalid_grant"
        expires = cred_val.get("expires")
        ref_ms = time.time() * 1000.0 if now_ms is None else now_ms
        if isinstance(expires, (int, float)) and ref_ms + FRESHEN_BUFFER_MS < float(expires):
            return "ok"
        updated, err = opencode_client.refresh_oauth_token(cred_val)
        if updated is not None:
            self._persist_refreshed_value(rec, updated)
            return "ok"
        if err == "invalid_grant":
            return "invalid_grant"
        return "transient"

    # -- add / login / remove / disable / alias / reorder --------------------

    def add_accounts(self, *, slot: int | None = None, alias: str | None = None) -> dict[str, Any]:
        """Sync OpenCode's stored credentials into opencswap slots."""
        before_active, before_records = self.list_records(sync=False)
        before_ids = {r.credential_id for r in before_records}

        active_num, records = self.list_records(sync=True)
        added = [r for r in records if r.credential_id not in before_ids]

        target_rec: AccountRecord | None = None
        if added:
            target_rec = added[-1]
        elif active_num is not None:
            target_rec = next((r for r in records if r.number == active_num), None)
        elif records:
            target_rec = records[-1]

        if target_rec is not None and slot is not None and slot != target_rec.number:
            self.move_slot(str(target_rec.number), slot)
            target_rec = self.get_record(slot, sync=False)

        if target_rec is not None and alias is not None:
            self.set_alias(str(target_rec.number), alias)
            target_rec = self.get_record(target_rec.number, sync=False)

        active_num, records = self.list_records(sync=False)
        return {
            "schemaVersion": SCHEMA_VERSION,
            "added": [_account_ref(r) for r in added],
            "activeAccountNumber": active_num,
            "totalAccounts": len(records),
            "target": _account_ref(target_rec),
        }

    def add_api_key(
        self,
        api_key: str,
        *,
        label: str | None = None,
        alias: str | None = None,
        slot: int | None = None,
    ) -> dict[str, Any]:
        if not api_key.strip():
            raise ValidationError("API key cannot be empty")
        opencode_client.connect_api_key(api_key.strip(), label=label)
        return self.add_accounts(slot=slot, alias=alias)

    def remove_account(self, identifier: str, *, keep_in_opencode: bool = False) -> dict[str, Any]:
        rec = self.resolve_account(identifier)
        if not keep_in_opencode:
            opencode_client.remove_credential(rec.credential_id)

        with FileLock(self.lock_file):
            seq = self._read_sequence_unlocked()
            accounts_raw = seq["accounts"]
            accounts_raw.pop(str(rec.number), None)
            seq["sequence"] = [n for n in seq.get("sequence", []) if int(n) != rec.number]
            if seq.get("activeAccountNumber") == rec.number:
                seq["activeAccountNumber"] = seq["sequence"][0] if seq["sequence"] else None
            self._write_sequence_unlocked(seq)
            self._cred_backup_path(rec.number).unlink(missing_ok=True)
        self.store.drop_slot(str(rec.number))
        return {
            "schemaVersion": SCHEMA_VERSION,
            "removed": _account_ref(rec),
            "keptInOpenCode": keep_in_opencode,
        }

    def set_account_disabled(self, identifier: str, disabled: bool) -> dict[str, Any]:
        rec = self.resolve_account(identifier)
        with FileLock(self.lock_file):
            seq = self._read_sequence_unlocked()
            row = seq["accounts"].get(str(rec.number))
            if row is None:
                raise AccountNotFoundError(f"Account #{rec.number} not found")
            if disabled:
                row["disabled"] = True
            else:
                row.pop("disabled", None)
            self._write_sequence_unlocked(seq)
        updated = self.get_record(rec.number, sync=False)
        return {
            "schemaVersion": SCHEMA_VERSION,
            "account": _account_ref(updated),
            "disabled": disabled,
        }

    def set_alias(self, identifier: str, alias: str | None) -> dict[str, Any]:
        rec = self.resolve_account(identifier)
        normalized: str = ""
        if alias is not None:
            try:
                normalized = normalize_alias(alias)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        with FileLock(self.lock_file):
            seq = self._read_sequence_unlocked()
            if normalized:
                for slot_str, row in seq["accounts"].items():
                    if int(slot_str) != rec.number and (row.get("alias") or "").lower() == normalized:
                        raise ValidationError(
                            f"Alias '{normalized}' is already assigned to Account #{slot_str}"
                        )
            row = seq["accounts"].get(str(rec.number))
            if row is None:
                raise AccountNotFoundError(f"Account #{rec.number} not found")
            if normalized:
                row["alias"] = normalized
            else:
                row.pop("alias", None)
            self._write_sequence_unlocked(seq)
        return {
            "schemaVersion": SCHEMA_VERSION,
            "account": _account_ref(self.get_record(rec.number, sync=False)),
            "alias": normalized or None,
        }

    def swap_slots(self, id_a: str, id_b: str) -> dict[str, Any]:
        rec_a = self.resolve_account(id_a)
        rec_b = self.resolve_account(id_b)
        if rec_a.number == rec_b.number:
            raise ValidationError("Cannot swap an account with itself")

        with FileLock(self.lock_file):
            seq = self._read_sequence_unlocked()
            sa, sb = str(rec_a.number), str(rec_b.number)
            row_a = seq["accounts"].pop(sa)
            row_b = seq["accounts"].pop(sb)
            seq["accounts"][sa] = row_b
            seq["accounts"][sb] = row_a
            if seq.get("activeAccountNumber") == rec_a.number:
                seq["activeAccountNumber"] = rec_b.number
            elif seq.get("activeAccountNumber") == rec_b.number:
                seq["activeAccountNumber"] = rec_a.number
            self._write_sequence_unlocked(seq)

            pa, pb = self._cred_backup_path(sa), self._cred_backup_path(sb)
            tmp = self.credentials_dir / ".swap.tmp"
            if pa.exists():
                shutil.move(str(pa), str(tmp))
            if pb.exists():
                shutil.move(str(pb), str(pa))
            if tmp.exists():
                shutil.move(str(tmp), str(pb))

        self.store.drop_slot(str(rec_a.number))
        self.store.drop_slot(str(rec_b.number))
        return {
            "schemaVersion": SCHEMA_VERSION,
            "swapped": [rec_a.number, rec_b.number],
        }

    def move_slot(self, identifier: str, target_slot: int) -> dict[str, Any]:
        if target_slot < 1:
            raise ValidationError("Slot number must be >= 1")
        rec = self.resolve_account(identifier)
        if rec.number == target_slot:
            return {"schemaVersion": SCHEMA_VERSION, "moved": [rec.number, target_slot]}
        occupant = self.get_record(target_slot, sync=False)
        if occupant is not None:
            return self.swap_slots(str(rec.number), str(target_slot))

        with FileLock(self.lock_file):
            seq = self._read_sequence_unlocked()
            src, dst = str(rec.number), str(target_slot)
            row = seq["accounts"].pop(src)
            seq["accounts"][dst] = row
            seq["sequence"] = [
                target_slot if int(n) == rec.number else int(n)
                for n in seq.get("sequence", [])
            ]
            if seq.get("activeAccountNumber") == rec.number:
                seq["activeAccountNumber"] = target_slot
            self._write_sequence_unlocked(seq)
            psrc, pdst = self._cred_backup_path(src), self._cred_backup_path(dst)
            if psrc.exists():
                shutil.move(str(psrc), str(pdst))
        self.store.drop_slot(str(rec.number))
        return {"schemaVersion": SCHEMA_VERSION, "moved": [rec.number, target_slot]}

    # -- switching -----------------------------------------------------------

    def switch_to(self, identifier: str | int) -> dict[str, Any]:
        """Switch OpenCode's active account to ``identifier``."""
        target = self.resolve_account(identifier)
        active_num, _ = self.list_records(sync=False)
        current = self.get_record(active_num, sync=False) if active_num is not None else None

        # Verify OpenCode's actual active state too
        live_creds = opencode_client.read_opencode_credentials()
        live_by_id = {str(c.get("id")): c for c in live_creds}
        live_target = live_by_id.get(target.credential_id)

        if live_target is None:
            backup = self._read_cred_backup(target.number)
            if not backup:
                raise SwitchError(
                    f"No credential backup found for Account #{target.number} ({target.display_name})"
                )
            opencode_client.import_credential_entry(backup)
        elif live_target.get("active") and current and current.number == target.number:
            return {
                "schemaVersion": SCHEMA_VERSION,
                "switched": False,
                "reason": "already-active",
                "from": _account_ref(current),
                "to": _account_ref(target),
                "warnings": [],
            }

        opencode_client.activate_credential(target.credential_id)

        with FileLock(self.lock_file):
            seq = self._read_sequence_unlocked()
            seq["activeAccountNumber"] = target.number
            self._write_sequence_unlocked(seq)

        return {
            "schemaVersion": SCHEMA_VERSION,
            "switched": True,
            "from": _account_ref(current),
            "to": _account_ref(target),
            "warnings": [],
        }

    def switch(self, *, strategy: str | None = None) -> dict[str, Any]:
        """Rotate or pick the next account according to ``strategy``."""
        active_num, records = self.list_records(sync=True)
        enabled = [r for r in records if not r.disabled]
        if not enabled:
            raise SwitchError("No enabled accounts available to switch to")
        if len(enabled) == 1 and active_num == enabled[0].number:
            return {
                "schemaVersion": SCHEMA_VERSION,
                "switched": False,
                "reason": "only-one-account",
                "from": _account_ref(enabled[0]),
                "to": _account_ref(enabled[0]),
                "warnings": [],
            }

        candidates = [r for r in enabled if r.number != active_num]
        if not candidates:
            candidates = enabled

        if strategy in ("best", "next-available"):
            entries = self.usage_entries_by_account(
                fetch={str(r.number) for r in enabled}
            )
            if strategy == "best":
                def score(rec: AccountRecord) -> tuple[float, int]:
                    entry = entries.get(str(rec.number))
                    val = entry.decision_value() if entry else None
                    h = account_headroom(val if isinstance(val, dict) else None)
                    return (-(h if h is not None else -1.0), rec.number)

                chosen = min(candidates, key=score)
                res = self.switch_to(chosen.number)
                res["strategy"] = strategy
                return res

            # next-available: rotate in sequence order skipping 0 headroom
            ordered = self._rotated_after(enabled, active_num)
            for rec in ordered:
                entry = entries.get(str(rec.number))
                val = entry.decision_value() if entry else None
                h = account_headroom(val if isinstance(val, dict) else None)
                if h is None or h > 0.0:
                    res = self.switch_to(rec.number)
                    res["strategy"] = strategy
                    return res
            chosen = ordered[0]
            res = self.switch_to(chosen.number)
            res["strategy"] = strategy
            res["warnings"] = ["All accounts appear at 0% headroom; rotated anyway"]
            return res

        ordered = self._rotated_after(enabled, active_num)
        return self.switch_to(ordered[0].number)

    @staticmethod
    def _rotated_after(records: list[AccountRecord], active_num: int | None) -> list[AccountRecord]:
        if active_num is None:
            return records
        nums = [r.number for r in records]
        if active_num not in nums:
            return records
        idx = nums.index(active_num)
        rotated = records[idx + 1 :] + records[:idx]
        return rotated or records

    # -- usage fetching ------------------------------------------------------

    def _fetch_one_slot(
        self,
        rec: AccountRecord,
        *,
        is_active: bool,
        threshold: float,
        now: float,
    ) -> UsageEntry:
        slot = str(rec.number)
        if rec.kind == "api_key":
            return self.store.record_sentinel(slot, USAGE_API_KEY, now=now)

        cred_val = self.read_account_credentials(rec.number)
        if not cred_val:
            return self.store.record_sentinel(slot, USAGE_NO_CREDENTIALS, now=now)

        expires = cred_val.get("expires")
        if isinstance(expires, (int, float)) and (now * 1000.0) + FRESHEN_BUFFER_MS >= float(expires):
            freshen_res = self.freshen_slot(rec.number, now_ms=now * 1000.0)
            if freshen_res == "invalid_grant":
                return self.store.record_sentinel(slot, USAGE_RELOGIN_REQUIRED, now=now)
            cred_val = self.read_account_credentials(rec.number) or cred_val

        try:
            usage = opencode_client.fetch_go_usage(cred_val)
            return self.store.record_success(
                slot, usage, is_active=is_active, threshold=threshold, now=now
            )
        except FetchError as exc:
            if exc.kind == "http-401":
                updated, refresh_err = opencode_client.refresh_oauth_token(cred_val)
                if updated is not None:
                    self._persist_refreshed_value(rec, updated)
                    try:
                        usage = opencode_client.fetch_go_usage(updated)
                        return self.store.record_success(
                            slot, usage, is_active=is_active, threshold=threshold, now=now
                        )
                    except FetchError as retry_exc:
                        exc = retry_exc
                elif refresh_err == "invalid_grant":
                    return self.store.record_sentinel(slot, USAGE_RELOGIN_REQUIRED, now=now)

            if is_active and exc.kind not in ("no-go-plan",):
                local_usage = opencode_client.fetch_active_local_usage()
                if local_usage is not None:
                    return self.store.record_success(
                        slot, local_usage, is_active=True, threshold=threshold, now=now
                    )

            if exc.kind == "no-go-plan":
                return self.store.record_sentinel(slot, USAGE_NO_GO_PLAN, now=now)
            return self.store.record_error(
                slot, exc.kind, retry_after=exc.retry_after, now=now
            )

    def usage_entries_by_account(
        self,
        *,
        fetch: set[str] | None = None,
        force: bool = False,
        scheduled: bool = False,
        now: float | None = None,
    ) -> dict[str, UsageEntry]:
        """Return ``slot_str -> UsageEntry`` for all accounts, fetching requested ones."""
        ref_now = time.time() if now is None else now
        active_num, records = self.list_records(sync=True)
        existing = self.store.read_all()
        threshold = self._effective_threshold()

        to_fetch: list[AccountRecord] = []
        result: dict[str, UsageEntry] = {}

        for rec in records:
            slot = str(rec.number)
            entry = existing.get(slot) or UsageEntry(slot=slot)
            result[slot] = entry
            if fetch is not None and slot not in fetch:
                continue
            if fetch is None and not force:
                # Default list/widget behavior: serve fresh cache inside SERVE_TTL_S
                if entry.fresh(ref_now) and entry.sentinel is None:
                    continue
            if not force:
                if entry.backoff_until is not None and ref_now < entry.backoff_until:
                    continue
                if scheduled and entry.next_poll_at is not None and ref_now < entry.next_poll_at:
                    continue
                if entry.sentinel == USAGE_RELOGIN_REQUIRED:
                    # Only skip re-fetch if token wasn't replaced
                    continue
            to_fetch.append(rec)

        if len(to_fetch) == 1:
            rec = to_fetch[0]
            result[str(rec.number)] = self._fetch_one_slot(
                rec,
                is_active=(rec.number == active_num),
                threshold=threshold,
                now=ref_now,
            )
        elif len(to_fetch) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(to_fetch))) as pool:
                futures = {
                    pool.submit(
                        self._fetch_one_slot,
                        rec,
                        is_active=(rec.number == active_num),
                        threshold=threshold,
                        now=ref_now,
                    ): str(rec.number)
                    for rec in to_fetch
                }
                for fut, slot in futures.items():
                    result[slot] = fut.result()

        return result

    # -- widget & status payloads -------------------------------------------

    def build_widget_payload(
        self,
        *,
        refresh: bool = False,
        fetch: set[str] | None = None,
        now: float | None = None,
        auto_service_active: bool = False,
        quarantined: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build the unified payload for the Plasma widget and ``opencode-go-usage``."""
        active_num, records = self.list_records(sync=True)
        fetch_set = {str(r.number) for r in records} if refresh else fetch
        entries = self.usage_entries_by_account(fetch=fetch_set, force=refresh, now=now)
        settings = load_settings(self.data_dir)
        quarantined = quarantined or {}

        account_rows: list[dict[str, Any]] = []
        active_row: dict[str, Any] | None = None
        ref_now = time.time() if now is None else now

        for rec in records:
            slot = str(rec.number)
            entry = entries.get(slot) or UsageEntry(slot=slot)
            is_active = rec.number == active_num
            q_info = quarantined.get(slot)
            usage = entry.last_good
            usage_json = _usage_to_json(usage) if isinstance(usage, dict) else {}
            rolling = usage_json.get("rolling", {"percent": 0, "limited": False, "resetsAt": 0})
            weekly = usage_json.get("weekly", {"percent": 0, "limited": False, "resetsAt": 0})
            monthly = usage_json.get("monthly", {"percent": 0, "limited": False, "resetsAt": 0})

            b_pct = binding_pct(usage) or 0.0
            r_pct = float(rolling.get("percent", 0) or 0)
            w_pct = float(weekly.get("percent", 0) or 0)
            m_pct = float(monthly.get("percent", 0) or 0)
            if w_pct >= r_pct and w_pct >= m_pct:
                highest_label = "Weekly"
            elif m_pct >= r_pct and m_pct >= w_pct:
                highest_label = "Monthly"
            else:
                highest_label = "5-hour"

            stale = False
            err_text = ""
            ok = isinstance(usage, dict) and entry.sentinel is None
            if entry.sentinel is not None:
                ok = False
                err_text = entry.sentinel
            elif entry.last_error:
                if isinstance(usage, dict):
                    stale = True
                    err_text = f"Cached ({entry.last_error})"
                else:
                    ok = False
                    err_text = entry.last_error
            elif entry.fetched_at is not None and (ref_now - entry.fetched_at) > poll_policy.CANDIDATE_MAX_INTERVAL_S:
                stale = True

            row = {
                "slot": rec.number,
                "credentialId": rec.credential_id,
                "label": rec.label,
                "alias": rec.alias,
                "email": rec.email,
                "displayName": rec.display_name,
                "orgId": rec.org_id,
                "orgName": rec.org_name,
                "kind": rec.kind,
                "active": is_active,
                "disabled": rec.disabled,
                "quarantined": bool(q_info),
                "quarantineReason": (q_info or {}).get("reason", "") if isinstance(q_info, dict) else "",
                "ok": ok,
                "stale": stale,
                "error": err_text,
                "rolling": rolling,
                "weekly": weekly,
                "monthly": monthly,
                "highestPercent": round(b_pct, 2),
                "highestLabel": highest_label,
                "workspace": rec.org_name or rec.label,
                "consoleURL": rec.console_url,
                "updated": int((entry.fetched_at or ref_now) * 1000),
            }
            account_rows.append(row)
            if is_active:
                active_row = row

        # Backwards-compatible top-level keys (matching original opencode-go-usage)
        if active_row is not None:
            top = {
                "ok": active_row["ok"],
                "stale": active_row["stale"],
                "rolling": active_row["rolling"],
                "weekly": active_row["weekly"],
                "monthly": active_row["monthly"],
                "workspace": active_row["displayName"],
                "consoleURL": active_row["consoleURL"],
                "updated": active_row["updated"],
            }
            if active_row["error"]:
                top["error"] = active_row["error"]
        else:
            top = {
                "ok": False,
                "stale": False,
                "error": "No OpenCode Console accounts connected",
                "rolling": {"percent": 0, "limited": False, "resetsAt": 0},
                "weekly": {"percent": 0, "limited": False, "resetsAt": 0},
                "monthly": {"percent": 0, "limited": False, "resetsAt": 0},
                "workspace": "",
                "consoleURL": opencode_client.DEFAULT_SERVER,
                "updated": int(ref_now * 1000),
            }

        payload = {
            **top,
            "schemaVersion": SCHEMA_VERSION,
            "activeSlot": active_num,
            "activeCredentialId": active_row["credentialId"] if active_row else None,
            "autoServiceActive": auto_service_active,
            "threshold": settings.threshold,
            "strategy": settings.strategy,
            "accounts": account_rows,
        }
        self._write_widget_cache(payload)
        return payload

    def _write_widget_cache(self, payload: dict[str, Any]) -> None:
        try:
            cache_path = get_widget_cache_path()
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(cache_path, payload)
        except Exception:
            pass

    # -- export / import / purge ---------------------------------------------

    def export_accounts(self, out_path: str | Path, *, account: str | None = None) -> int:
        active_num, records = self.list_records(sync=True)
        if account is not None:
            records = [self.resolve_account(account)]
        exported_rows: list[dict[str, Any]] = []
        for rec in records:
            entry = self.read_account_entry(rec.number)
            exported_rows.append(
                {
                    "slot": rec.number,
                    "record": rec.to_dict(),
                    "credential": entry,
                }
            )
        payload = {
            "schemaVersion": SCHEMA_VERSION,
            "exportedAt": get_timestamp(),
            "activeAccountNumber": active_num,
            "accounts": exported_rows,
        }
        dest = Path(out_path).expanduser()
        atomic_write_json(dest, payload)
        return len(exported_rows)

    def import_accounts(self, in_path: str | Path, *, force: bool = False) -> dict[str, int]:
        src = Path(in_path).expanduser()
        try:
            data = json.loads(src.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValidationError(f"Could not read export file '{src}': {exc}") from exc
        rows = data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ValidationError("Invalid opencswap export file format")

        imported = 0
        skipped = 0
        live_ids = {str(c.get("id")) for c in opencode_client.read_opencode_credentials()}
        for item in rows:
            if not isinstance(item, dict):
                continue
            cred = item.get("credential")
            rec_dict = item.get("record") if isinstance(item.get("record"), dict) else {}
            if not isinstance(cred, dict) or not cred.get("id"):
                skipped += 1
                continue
            cid = str(cred["id"])
            if cid in live_ids and not force:
                skipped += 1
                continue
            if cid in live_ids and force:
                opencode_client.remove_credential(cid)
            opencode_client.import_credential_entry(cred)
            imported += 1

        self.sync_with_opencode()
        # Restore aliases if present
        for item in rows:
            if not isinstance(item, dict):
                continue
            rec_dict = item.get("record") if isinstance(item.get("record"), dict) else {}
            alias = rec_dict.get("alias")
            cred = item.get("credential") if isinstance(item.get("credential"), dict) else {}
            cid = str(cred.get("id") or "")
            if alias and cid:
                try:
                    self.set_alias(cid, str(alias))
                except Exception:
                    pass
        return {"imported": imported, "skipped": skipped}

    def purge(self) -> None:
        """Delete all opencswap state and backups (leaves OpenCode credentials intact)."""
        if self.data_dir.exists():
            shutil.rmtree(self.data_dir)
