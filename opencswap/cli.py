"""Command-line interface for opencswap (``ocswap`` / ``opencswap``)."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import webbrowser
from typing import Any

from opencswap import __version__, opencode_client, systemd
from opencswap.exceptions import OpenCSwapError
from opencswap.models import SCHEMA_VERSION, format_age, fresh_reset_strings
from opencswap.settings import (
    SETTING_SPECS,
    effective_settings,
    format_setting_value,
    load_settings,
    merged_with_cli,
    set_setting,
    setting_spec,
    settings_path,
    unset_setting,
)
from opencswap.switcher import OpenCodeAccountSwitcher


def _prog_name() -> str:
    name = os.path.basename(sys.argv[0] or "")
    if not name or name in ("__main__", "python", "python3"):
        return "ocswap"
    return name


def _error_envelope(exc: Exception) -> dict[str, Any]:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "error": {"type": type(exc).__name__, "message": str(exc)},
    }


def _extract_device_code(instructions: str) -> str:
    m = re.search(r"([A-Z0-9]{4,}-[A-Z0-9]{4,})", instructions or "")
    if m:
        return m.group(1)
    m = re.search(r"Enter code:\s*(\S+)", instructions or "")
    return m.group(1) if m else ""


def _print_usage_rows(row: dict[str, Any]) -> None:
    if not row["ok"] and not row["stale"]:
        print(f"    usage: {row['error'] or 'unavailable'}")
        return
    for key, label in (("rolling", "5h"), ("weekly", "7d"), ("monthly", "30d")):
        w = row.get(key) or {}
        pct = float(w.get("percent", 0) or 0)
        cell = fresh_reset_strings(w)
        lim = "  (!)" if w.get("limited") else ""
        if cell:
            countdown, clock = cell
            print(f"    {label + ':':<4} {pct:>3.0f}%   resets {clock:<12}  in {countdown}{lim}")
        else:
            print(f"    {label + ':':<4} {pct:>3.0f}%{lim}")
    if row.get("stale") and row.get("updated"):
        print(f"    note: stale ({format_age(int(row['updated']))})")


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _cmd_auto(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} auto",
        description="Poll OpenCode usage and auto-switch accounts before hitting limits.",
    )
    parser.add_argument("--once", action="store_true", help="Evaluate once and exit")
    parser.add_argument("--json", action="store_true", help="Emit JSONL events")
    parser.add_argument("--interval", type=float, metavar="SECONDS", help="Poll interval (min 15; default 60)")
    parser.add_argument("--threshold", type=float, metavar="PCT", help="Switch threshold pct (50-99.9; default 90)")
    parser.add_argument("--cooldown", type=float, metavar="SECONDS", help="Minimum seconds between proactive switches")
    parser.add_argument("--strategy", choices=("best", "consume-first"), help="Target selection strategy")
    parser.add_argument("--include-api-key-accounts", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--dry-run", action="store_true", help="Evaluate without switching")
    args = parser.parse_args(argv)

    from opencswap.autoswitch import AutoSwitchEngine, AutoSwitchEvent

    def emit_json(ev: AutoSwitchEvent) -> None:
        print(json.dumps(ev.to_json()), flush=True)

    def emit_human(ev: AutoSwitchEvent) -> None:
        stamp = time.strftime("%H:%M:%S")
        print(f"{stamp}  {ev.human()}", flush=True)

    switcher = OpenCodeAccountSwitcher()
    settings = merged_with_cli(load_settings(switcher.data_dir), args)
    engine = AutoSwitchEngine(
        switcher,
        settings,
        emit_json if args.json else emit_human,
        dry_run=args.dry_run,
    )

    if args.once:
        return engine.tick().value

    signal.signal(signal.SIGTERM, lambda *_: engine.stop())
    if not args.json:
        print(
            f"Auto-switch running: threshold {settings.threshold:.0f}%, "
            f"every {settings.interval_seconds:.0f}s, strategy={settings.strategy}"
            f"{' (dry-run)' if args.dry_run else ''} — Ctrl-C to stop",
            flush=True,
        )
    return engine.run_loop()


def _cmd_config(argv: list[str]) -> int:
    key_lines = "\n".join(
        f"  {spec.dotted:<32} {spec.help} (default {format_setting_value(spec.default)})"
        for spec in SETTING_SPECS.values()
    )
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} config",
        description="Read and edit opencswap settings (settings.json).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"Keys:\n{key_lines}",
    )
    parser.add_argument("--json", action="store_true", help="JSON output")
    sub = parser.add_subparsers(dest="action", metavar="{list,get,set,unset,path}")
    p_list = sub.add_parser("list", help="Show effective settings")
    p_get = sub.add_parser("get", help="Print one setting")
    p_get.add_argument("key", metavar="KEY")
    for p in (p_list, p_get):
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_set = sub.add_parser("set", help="Set a setting value")
    p_set.add_argument("key", metavar="KEY")
    p_set.add_argument("value", metavar="VALUE")
    p_set.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p_unset = sub.add_parser("unset", help="Reset a setting to default")
    p_unset.add_argument("key", metavar="KEY")
    p_unset.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    sub.add_parser("path", help="Print settings.json path")

    args = parser.parse_args(argv)
    json_mode = bool(getattr(args, "json", False))
    action = args.action or "list"
    switcher = OpenCodeAccountSwitcher()
    root = switcher.data_dir

    if action == "path":
        print(settings_path(root))
        return 0
    if action == "list":
        rows = effective_settings(root)
        if json_mode:
            print(
                json.dumps(
                    {
                        "schemaVersion": SCHEMA_VERSION,
                        "path": str(settings_path(root)),
                        "settings": [
                            {"key": spec.dotted, "value": val, "isSet": is_set}
                            for spec, val, is_set in rows
                        ],
                    },
                    indent=2,
                )
            )
        else:
            kw = max(len(spec.dotted) for spec, _, _ in rows)
            for spec, val, is_set in rows:
                suffix = "" if is_set else "  (default)"
                print(f"{spec.dotted:<{kw}}  {format_setting_value(val)}{suffix}")
        return 0
    if action == "get":
        spec = setting_spec(args.key)
        val, is_set = next((v, s) for sp, v, s in effective_settings(root) if sp is spec)
        if json_mode:
            print(json.dumps({"schemaVersion": SCHEMA_VERSION, "key": spec.dotted, "value": val, "isSet": is_set}, indent=2))
        else:
            print(format_setting_value(val))
        return 0
    if action == "set":
        val = set_setting(root, args.key, args.value)
        if json_mode:
            print(json.dumps({"schemaVersion": SCHEMA_VERSION, "key": args.key, "value": val}, indent=2))
        else:
            print(f"{args.key} = {format_setting_value(val)}")
        return 0
    if action == "unset":
        changed = unset_setting(root, args.key)
        default = setting_spec(args.key).default
        if json_mode:
            print(json.dumps({"schemaVersion": SCHEMA_VERSION, "key": args.key, "unset": changed, "value": default}, indent=2))
        elif changed:
            print(f"{args.key} unset (default: {format_setting_value(default)})")
        else:
            print(f"{args.key} is not set; nothing to do", file=sys.stderr)
        return 0
    return 0


def _cmd_login(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} login",
        description="Log in to a new OpenCode Console account via OAuth device flow.",
    )
    parser.add_argument("--label", help="Optional label for the credential")
    parser.add_argument("--alias", help="Optional short alias to assign after login")
    parser.add_argument("--slot", type=int, help="Optional slot number to assign after login")
    parser.add_argument("--no-browser", action="store_true", help="Don't auto-open browser")
    parser.add_argument("--start", action="store_true", help="Start login and return attempt info immediately")
    parser.add_argument("--poll", metavar="ATTEMPT_ID", help="Poll an active login attempt once")
    parser.add_argument("--cancel", metavar="ATTEMPT_ID", help="Cancel an active login attempt")
    parser.add_argument("--timeout", type=float, default=300.0, help="Interactive login timeout in seconds")
    parser.add_argument("--json", action="store_true", help="JSON output")
    args = parser.parse_args(argv)

    switcher = OpenCodeAccountSwitcher()

    if args.cancel:
        opencode_client.cancel_oauth_login(args.cancel)
        if args.json:
            print(json.dumps({"schemaVersion": SCHEMA_VERSION, "cancelled": True, "attemptID": args.cancel}))
        else:
            print(f"Cancelled login attempt {args.cancel}")
        return 0

    if args.poll:
        res = opencode_client.poll_oauth_login(args.poll)
        status = res.get("status", "pending")
        out: dict[str, Any] = {"schemaVersion": SCHEMA_VERSION, **res}
        if status == "complete":
            added = switcher.add_accounts(slot=args.slot, alias=args.alias)
            out["added"] = added
            switcher.build_widget_payload(refresh=True, auto_service_active=systemd.is_service_active())
        if args.json:
            print(json.dumps(out))
        else:
            print(f"status: {status}")
        return 0 if status != "failed" else 1

    attempt = opencode_client.start_oauth_login(label=args.label)
    code = _extract_device_code(attempt.get("instructions", ""))
    start_payload = {
        "schemaVersion": SCHEMA_VERSION,
        "attemptID": attempt["attemptID"],
        "url": attempt.get("url", ""),
        "instructions": attempt.get("instructions", ""),
        "code": code,
        "mode": attempt.get("mode", "auto"),
    }

    if args.start:
        if args.json:
            print(json.dumps(start_payload))
        else:
            print(f"Open: {start_payload['url']}")
            if start_payload["instructions"]:
                print(start_payload["instructions"])
            print(f"attemptID: {start_payload['attemptID']}")
        return 0

    if not args.json:
        print(f"Open this URL to sign in to OpenCode:\n  {start_payload['url']}")
        if start_payload["instructions"]:
            print(f"  {start_payload['instructions']}")
        if not args.no_browser and start_payload["url"]:
            try:
                webbrowser.open(start_payload["url"])
            except Exception:
                pass
        print("Waiting for authorization...", flush=True)

    deadline = time.monotonic() + args.timeout
    try:
        while time.monotonic() < deadline:
            res = opencode_client.poll_oauth_login(attempt["attemptID"])
            st = res.get("status")
            if st == "complete":
                added = switcher.add_accounts(slot=args.slot, alias=args.alias)
                switcher.build_widget_payload(refresh=True, auto_service_active=systemd.is_service_active())
                if args.json:
                    print(json.dumps({"schemaVersion": SCHEMA_VERSION, "status": "complete", "added": added}, indent=2))
                else:
                    target = added.get("target") or {}
                    print(
                        f"Logged in and added Account-{target.get('number')} "
                        f"({target.get('email') or target.get('label')})"
                    )
                return 0
            if st != "pending":
                msg = res.get("message") or f"Login {st}"
                if args.json:
                    print(json.dumps({"schemaVersion": SCHEMA_VERSION, "status": st, "message": msg}))
                else:
                    print(f"Error: {msg}", file=sys.stderr)
                return 1
            time.sleep(1.0)
    except KeyboardInterrupt:
        opencode_client.cancel_oauth_login(attempt["attemptID"])
        raise

    opencode_client.cancel_oauth_login(attempt["attemptID"])
    if args.json:
        print(json.dumps({"schemaVersion": SCHEMA_VERSION, "status": "timeout", "message": "Authorization timed out"}))
    else:
        print("Error: Authorization timed out", file=sys.stderr)
    return 1


def _cmd_service(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog=f"{_prog_name()} service",
        description="Manage the opencswap-auto.service systemd user daemon.",
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=("status", "install", "uninstall", "start", "stop", "restart", "toggle", "logs"),
    )
    parser.add_argument("--lines", "-n", type=int, default=40, help="Number of journal lines for logs")
    parser.add_argument("--json", action="store_true", help="JSON output")
    args = parser.parse_args(argv)

    if args.action == "install":
        unit = systemd.install_service()
        payload = {**systemd.service_status_payload(), "unitPath": str(unit)}
    elif args.action == "uninstall":
        systemd.uninstall_service()
        payload = systemd.service_status_payload()
    elif args.action == "start":
        systemd.start_service()
        payload = systemd.service_status_payload()
    elif args.action == "stop":
        systemd.stop_service()
        payload = systemd.service_status_payload()
    elif args.action == "restart":
        systemd.restart_service()
        payload = systemd.service_status_payload()
    elif args.action == "toggle":
        if systemd.is_service_active():
            systemd.stop_service()
        else:
            systemd.start_service()
        payload = systemd.service_status_payload()
    elif args.action == "logs":
        proc = subprocess.run(
            ["journalctl", "--user", "-u", systemd.SERVICE_NAME, "-n", str(args.lines), "--no-pager"],
            check=False,
        )
        return proc.returncode
    else:
        payload = systemd.service_status_payload()

    if args.json:
        print(json.dumps({"schemaVersion": SCHEMA_VERSION, **payload}, indent=2))
    else:
        state_str = "active" if payload["active"] else "inactive"
        en_str = "enabled" if payload["enabled"] else "disabled"
        linger_str = "linger=yes" if payload.get("linger") else "linger=no"
        print(f"{payload['service']}: {state_str} ({en_str}, {linger_str})")
        if not payload["installed"]:
            print("  Not installed — run 'ocswap service install'")
    return 0


def _cmd_alias(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"{_prog_name()} alias", description="Manage account aliases.")
    parser.add_argument("account", nargs="?", metavar="NUM|EMAIL")
    parser.add_argument("name", nargs="?", metavar="ALIAS")
    parser.add_argument("--unset", action="store_true", help="Remove alias")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    switcher = OpenCodeAccountSwitcher()
    if args.account is None:
        _, records = switcher.list_records(sync=True)
        aliases = [{"number": r.number, "alias": r.alias, "email": r.email} for r in records if r.alias]
        if args.json:
            print(json.dumps({"schemaVersion": SCHEMA_VERSION, "aliases": aliases}, indent=2))
        elif not aliases:
            print("No aliases configured.")
        else:
            for item in aliases:
                print(f"  {item['alias']} -> Account-{item['number']} ({item['email']})")
        return 0

    if args.unset:
        res = switcher.set_alias(args.account, None)
    elif args.name:
        res = switcher.set_alias(args.account, args.name)
    else:
        rec = switcher.resolve_account(args.account)
        if args.json:
            print(json.dumps({"schemaVersion": SCHEMA_VERSION, "number": rec.number, "alias": rec.alias or None}))
        else:
            print(rec.alias or "(none)")
        return 0

    if args.json:
        print(json.dumps(res, indent=2))
    else:
        acc = res["account"]
        if res["alias"]:
            print(f"Alias '{res['alias']}' set for Account-{acc['number']} ({acc['email'] or acc['label']})")
        else:
            print(f"Alias cleared for Account-{acc['number']}")
    return 0


def _cmd_swap(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"{_prog_name()} swap", description="Swap two accounts' slot numbers.")
    parser.add_argument("first", metavar="A")
    parser.add_argument("second", metavar="B")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    res = OpenCodeAccountSwitcher().swap_slots(args.first, args.second)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        a, b = res["swapped"]
        print(f"Swapped Account-{a} and Account-{b}")
    return 0


def _cmd_move(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"{_prog_name()} move", description="Move an account to a slot number.")
    parser.add_argument("account", metavar="NUM|EMAIL")
    parser.add_argument("slot", type=int, metavar="SLOT")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    res = OpenCodeAccountSwitcher().move_slot(args.account, args.slot)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        src, dst = res["moved"]
        print(f"Moved Account-{src} to slot {dst}")
    return 0


def _cmd_widget_data(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"{_prog_name()} widget-data")
    parser.add_argument("--refresh", action="store_true", help="Force fresh usage queries")
    parser.add_argument("--json", action="store_true", help="Emit JSON (always JSON)")
    args = parser.parse_args(argv)

    from opencswap.autoswitch import AutoSwitchEngine

    switcher = OpenCodeAccountSwitcher()
    state_path = switcher.data_dir / "autoswitch_state.json"
    quarantine_map: dict[str, Any] = {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("quarantine"), dict):
            quarantine_map = raw["quarantine"]
    except Exception:
        pass
    _ = AutoSwitchEngine
    payload = switcher.build_widget_payload(
        refresh=args.refresh,
        auto_service_active=systemd.is_service_active(),
        quarantined=quarantine_map,
    )
    print(json.dumps(payload, separators=(",", ":")))
    return 0


# ---------------------------------------------------------------------------
# Main parser
# ---------------------------------------------------------------------------

_SUBCOMMAND_FLAGS = {
    "help": "--help",
    "list": "--list",
    "ls": "--list",
    "status": "--status",
    "add": "--add-account",
    "add-key": "--add-key",
    "remove": "--remove-account",
    "rm": "--remove-account",
    "disable": "--disable-account",
    "enable": "--enable-account",
    "export": "--export",
    "import": "--import",
    "purge": "--purge",
}


def _translate_subcommand(argv: list[str]) -> list[str]:
    if not argv:
        return argv
    verb, rest = argv[0], argv[1:]
    if verb == "switch":
        if rest and not rest[0].startswith("-"):
            return ["--switch-to", *rest]
        return ["--switch", *rest]
    flag = _SUBCOMMAND_FLAGS.get(verb)
    if flag is not None:
        return [flag, *rest]
    return argv


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    try:
        if raw_argv and raw_argv[0] == "auto":
            return _cmd_auto(raw_argv[1:])
        if raw_argv and raw_argv[0] == "config":
            return _cmd_config(raw_argv[1:])
        if raw_argv and raw_argv[0] == "login":
            return _cmd_login(raw_argv[1:])
        if raw_argv and raw_argv[0] == "service":
            return _cmd_service(raw_argv[1:])
        if raw_argv and raw_argv[0] == "alias":
            return _cmd_alias(raw_argv[1:])
        if raw_argv and raw_argv[0] == "swap":
            return _cmd_swap(raw_argv[1:])
        if raw_argv and raw_argv[0] == "move":
            return _cmd_move(raw_argv[1:])
        if raw_argv and raw_argv[0] == "widget-data":
            return _cmd_widget_data(raw_argv[1:])
    except OpenCSwapError as exc:
        if "--json" in raw_argv:
            print(json.dumps(_error_envelope(exc)))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nOperation cancelled", file=sys.stderr)
        return 130

    if not raw_argv:
        raw_argv = ["list"]

    translated = _translate_subcommand(raw_argv)
    prog = _prog_name()

    parser = argparse.ArgumentParser(
        prog=prog,
        usage="%(prog)s <command> [args] [options]",
        description="""Multi-Account Switcher & Auto-Switcher for OpenCode

Commands:
  %(prog)s help                       show this help
  %(prog)s list                       list managed accounts and usage gauges
  %(prog)s status                     show current active account & auto service
  %(prog)s login                      sign in to a new OpenCode account (OAuth device)
  %(prog)s add                        capture/sync existing OpenCode accounts
  %(prog)s add-key [KEY|-]            connect an OpenCode Console API key
  %(prog)s switch                     rotate to the next account
  %(prog)s switch <num|email|alias>   switch to a specific account
  %(prog)s remove <num|email|alias>   remove an account
  %(prog)s disable <num|email|alias>  hold an account out of auto-rotation
  %(prog)s enable <num|email|alias>   return a disabled account to rotation
  %(prog)s alias <num|email> <name>   set a short alias
  %(prog)s swap <a> <b>               exchange two accounts' slot numbers
  %(prog)s move <a> <slot>            move an account to a slot
  %(prog)s auto                       auto-switch when nearing rate limits
  %(prog)s service [install|start|stop|status|logs]
                                      manage the opencswap-auto systemd user service
  %(prog)s config [set KEY VALUE]     view or update settings.json
  %(prog)s export <path>              export accounts backup
  %(prog)s import <path>              import accounts backup
  %(prog)s widget-data [--refresh]    JSON payload for the Plasma taskbar widget
  %(prog)s purge                      remove all opencswap data""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--json", action="store_true", help="Emit JSON to stdout")
    parser.add_argument("--refresh", action="store_true", help="Force fresh usage fetch")
    parser.add_argument("--strategy", choices=["best", "next-available"], help="Switch strategy")
    parser.add_argument("--slot", type=int, help="Target slot number")
    parser.add_argument("--alias", help="Alias for added account")
    parser.add_argument("--label", help="Label for added API key")
    parser.add_argument("--account", help="Filter export to one account")
    parser.add_argument("--force", action="store_true", help="Overwrite existing accounts on import")
    parser.add_argument("--keep-in-opencode", action="store_true", help="Keep credential in OpenCode DB on remove")

    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument("--list", action="store_true", help=argparse.SUPPRESS)
    group.add_argument("--status", action="store_true", help=argparse.SUPPRESS)
    group.add_argument("--add-account", action="store_true", help=argparse.SUPPRESS)
    group.add_argument("--add-key", nargs="?", const="", metavar="KEY|-", help=argparse.SUPPRESS)
    group.add_argument("--remove-account", metavar="NUM|EMAIL", help=argparse.SUPPRESS)
    group.add_argument("--disable-account", metavar="NUM|EMAIL", help=argparse.SUPPRESS)
    group.add_argument("--enable-account", metavar="NUM|EMAIL", help=argparse.SUPPRESS)
    group.add_argument("--switch", action="store_true", help=argparse.SUPPRESS)
    group.add_argument("--switch-to", metavar="NUM|EMAIL", help=argparse.SUPPRESS)
    group.add_argument("--export", metavar="PATH", help=argparse.SUPPRESS)
    group.add_argument("--import", dest="import_", metavar="PATH", help=argparse.SUPPRESS)
    group.add_argument("--purge", action="store_true", help=argparse.SUPPRESS)

    args = parser.parse_args(translated)
    switcher = OpenCodeAccountSwitcher()

    try:
        if args.add_account:
            res = switcher.add_accounts(slot=args.slot, alias=args.alias)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                added = res["added"]
                if added:
                    for item in added:
                        print(f"Added Account-{item['number']} ({item['email'] or item['label']})")
                elif res["target"]:
                    t = res["target"]
                    print(f"Account-{t['number']} ({t['email'] or t['label']}) is already managed ({res['totalAccounts']} total)")
                else:
                    print("No OpenCode Console accounts found. Run 'ocswap login' to sign in.")
            return 0

        if args.add_key is not None:
            key = args.add_key
            if key == "-":
                key = sys.stdin.read().strip()
            elif not key:
                import getpass

                key = getpass.getpass("OpenCode Console API key: ").strip()
            res = switcher.add_api_key(key, label=args.label, alias=args.alias, slot=args.slot)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                t = res.get("target") or {}
                print(f"Connected API key as Account-{t.get('number')} ({t.get('label')})")
            return 0

        if args.remove_account is not None:
            res = switcher.remove_account(args.remove_account, keep_in_opencode=args.keep_in_opencode)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                rem = res["removed"]
                print(f"Removed Account-{rem['number']} ({rem['email'] or rem['label']})")
            return 0

        if args.disable_account is not None:
            res = switcher.set_account_disabled(args.disable_account, True)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                acc = res["account"]
                print(f"Disabled Account-{acc['number']} ({acc['email'] or acc['label']}) from auto-rotation")
            return 0

        if args.enable_account is not None:
            res = switcher.set_account_disabled(args.enable_account, False)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                acc = res["account"]
                print(f"Enabled Account-{acc['number']} ({acc['email'] or acc['label']}) for auto-rotation")
            return 0

        if args.switch:
            res = switcher.switch(strategy=args.strategy)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                to_acc = res.get("to") or {}
                if res.get("switched"):
                    print(f"Switched to Account-{to_acc['number']} ({to_acc.get('email') or to_acc.get('label')})")
                else:
                    print(f"Already on Account-{to_acc.get('number')} ({res.get('reason', '')})")
            return 0

        if args.switch_to is not None:
            res = switcher.switch_to(args.switch_to)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                to_acc = res.get("to") or {}
                if res.get("switched"):
                    print(f"Switched to Account-{to_acc['number']} ({to_acc.get('email') or to_acc.get('label')})")
                else:
                    print(f"Account-{to_acc.get('number')} ({to_acc.get('email') or to_acc.get('label')}) is already active")
            return 0

        if args.export is not None:
            count = switcher.export_accounts(args.export, account=args.account)
            if args.json:
                print(json.dumps({"schemaVersion": SCHEMA_VERSION, "exported": count, "path": args.export}, indent=2))
            else:
                print(f"Exported {count} account(s) to {args.export}")
            return 0

        if args.import_ is not None:
            res = switcher.import_accounts(args.import_, force=args.force)
            if args.json:
                print(json.dumps({"schemaVersion": SCHEMA_VERSION, **res}, indent=2))
            else:
                print(f"Imported {res['imported']} account(s), skipped {res['skipped']}")
            return 0

        if args.purge:
            switcher.purge()
            if args.json:
                print(json.dumps({"schemaVersion": SCHEMA_VERSION, "purged": True}))
            else:
                print("Purged all opencswap data.")
            return 0

        if args.status:
            payload = switcher.build_widget_payload(
                refresh=args.refresh,
                auto_service_active=systemd.is_service_active(),
            )
            active = next((a for a in payload["accounts"] if a["active"]), None)
            if args.json:
                print(
                    json.dumps(
                        {
                            "schemaVersion": SCHEMA_VERSION,
                            "active": active,
                            "totalAccounts": len(payload["accounts"]),
                            "autoService": systemd.service_status_payload(),
                        },
                        indent=2,
                    )
                )
            else:
                if active is None:
                    print("No active OpenCode account. Run 'ocswap login' to sign in.")
                else:
                    alias_part = f" ({active['alias']})" if active["alias"] else ""
                    print(
                        f"Active: Account-{active['slot']}{alias_part} "
                        f"{active['email'] or active['label']} [{active['orgName'] or 'Default'}]"
                    )
                    _print_usage_rows(active)
                svc = systemd.service_status_payload()
                print(f"Auto service: {'active' if svc['active'] else 'inactive'} ({svc['service']})")
            return 0

        # Default: list
        state_q: dict[str, Any] = {}
        try:
            st = json.loads((switcher.data_dir / "autoswitch_state.json").read_text(encoding="utf-8"))
            if isinstance(st, dict) and isinstance(st.get("quarantine"), dict):
                state_q = st["quarantine"]
        except Exception:
            pass
        payload = switcher.build_widget_payload(
            refresh=args.refresh,
            auto_service_active=systemd.is_service_active(),
            quarantined=state_q,
        )
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0

        accounts = payload["accounts"]
        if not accounts:
            print("No OpenCode accounts found. Run 'ocswap login' or 'opencode auth login opencode'.")
            return 0

        print(f"Managed OpenCode accounts ({len(accounts)}):")
        for row in accounts:
            marker = "*" if row["active"] else " "
            flags: list[str] = []
            if row["active"]:
                flags.append("active")
            if row["disabled"]:
                flags.append("disabled")
            if row["quarantined"]:
                flags.append("quarantined")
            if row["kind"] == "api_key":
                flags.append("api-key")
            alias_s = f" [{row['alias']}]" if row["alias"] else ""
            org_s = row["orgName"] or row["label"] or "Default"
            flag_s = f" ({', '.join(flags)})" if flags else ""
            ident = row["email"] or row["label"] or row["credentialId"]
            print(f" {marker} Account-{row['slot']}{alias_s}: {ident} [{org_s}]{flag_s}")
            _print_usage_rows(row)
        svc_str = "ON" if payload["autoServiceActive"] else "OFF"
        print(f"\nAuto-switch: {svc_str} · threshold {payload['threshold']:.0f}% · strategy {payload['strategy']}")
        return 0
    except OpenCSwapError as exc:
        if args.json:
            print(json.dumps(_error_envelope(exc), indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nOperation cancelled", file=sys.stderr)
        return 130
