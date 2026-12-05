# opencswap (`ocswap`)

Multi-account switcher, usage monitor, always-on auto-switch daemon (`ocswap auto`), and KDE Plasma 6 taskbar widget for **OpenCode Go / OpenCode Console**.

Designed to replicate `claude-swap` (`cswap`) for OpenCode with native integration into OpenCode's credential store (`opencode.db`), local background server (`opencode serve`), and upstream usage endpoint (`/zen/go/v1/usage`).

---

## Quick Setup (Human & AI-Agent Friendly)

### Prerequisites

- Python `>= 3.11` and [`uv`](https://docs.astral.sh/uv/) (or `pip`)
- OpenCode CLI (`~/.opencode/bin/opencode` or on `PATH`), ideally with `opencode-serve.service` running
- *(Optional, for taskbar widget)* KDE Plasma `>= 6.0` (`kpackagetool6`, `plasmashell`)

### 1. Install the CLI (`ocswap` / `opencswap`)

```bash
uv tool install --force --editable /path/to/opencswap
# Verify:
ocswap --version
```

### 2. Enable the Always-On Auto-Switch Daemon (with Linger & Restart)

```bash
ocswap service install
# Installs ~/.config/systemd/user/opencswap-auto.service with:
#   Restart=always, RestartSec=30, StartLimitIntervalSec=0
# Runs: systemctl --user daemon-reload && systemctl --user enable --now opencswap-auto.service
# Runs: loginctl enable-linger "$USER"

ocswap service status
# Expected: opencswap-auto.service: active (enabled, linger=yes)
```

### 3. Add / Sign In to OpenCode Accounts

```bash
# Option A: Capture accounts already logged into OpenCode
ocswap add

# Option B: Sign in to a new account via OAuth device flow
ocswap login
ocswap login --alias work        # optional short alias

# Option C: Connect an OpenCode Console API key
ocswap add-key <API_KEY> --label "Work" --alias work-key
```

### 4. Install or Upgrade the KDE Plasma 6 Taskbar Widget

```bash
# Fresh install:
kpackagetool6 --type Plasma/Applet --install ./plasmoid/org.xmactahoe.opencode-usage

# Or upgrade an existing installation:
kpackagetool6 --type Plasma/Applet --upgrade ./plasmoid/org.xmactahoe.opencode-usage

# Reload Plasma shell so the taskbar picks up changes:
systemctl --user restart plasma-plasmashell.service
```

*(Optional)* If an external script calls `~/.local/bin/opencode-go-usage`, point it at `ocswap`:

```bash
cat <<'EOF' > ~/.local/bin/opencode-go-usage
#!/usr/bin/env bash
exec "${HOME}/.local/bin/ocswap" widget-data --refresh --json
EOF
chmod +x ~/.local/bin/opencode-go-usage
```

---

## Guide for AI Agents

If you are an AI coding agent setting up or operating `opencswap` on a user's machine:

### Non-Interactive / JSON Commands

All operational commands support `--json` and deterministic exit codes:

```bash
# Inspect all accounts, usage windows, and daemon state:
ocswap list --json
ocswap status --json
ocswap widget-data --json            # cached (fast)
ocswap widget-data --refresh --json  # forces fresh upstream fetch

# Capture existing OpenCode credentials without browser login:
ocswap add --json

# Drive OAuth device login from a UI or script without blocking:
ocswap login --start --json          # returns {"attemptID", "url", "code", "instructions"}
ocswap login --poll <ATTEMPT_ID> --json
ocswap login --cancel <ATTEMPT_ID> --json

# Switch accounts:
ocswap switch --json                 # rotate to next enabled account
ocswap switch --strategy best --json # pick account with highest remaining headroom
ocswap switch 2 --json               # switch by slot number, alias, email, or cred_id

# Manage auto-switch service (with linger):
ocswap service install --json
ocswap service status --json
ocswap service toggle --json
ocswap service restart --json

# Evaluate one auto-switch tick (dry-run or live):
ocswap auto --once --dry-run --json
ocswap auto --once --json
```

### Exit Codes for `ocswap auto --once`

| Code | Outcome | Meaning |
| --- | --- | --- |
| `0` | `SWITCHED` | Switched active account (or would switch in `--dry-run`) |
| `1` | `ERROR` | Unhandled error or token refresh network failure |
| `2` | `NO_ACTION` | Below threshold, in cooldown, no active account, or `consume-first` already optimal |
| `3` | `BLOCKED` | Wanted to switch, but no candidates available or all accounts exhausted |

### Key Files & Environment Overrides

| Path / Env Var | Purpose |
| --- | --- |
| `~/.local/share/opencswap/` (`OPENCSWAP_HOME`) | Slot registry (`sequence.json`), credential backups (`credentials/`), `settings.json`, `autoswitch_state.json`, `cache/usage_store.json` |
| `~/.local/share/opencode/opencode.db` (`OPENCODE_DATA_DIR`) | OpenCode SQLite credential table (`integration_id = 'opencode'`) |
| `~/.config/opencode/service.json` (`OPENCODE_CONFIG_DIR`) | Local `opencode serve` host, port, and Basic auth password |
| `~/.config/systemd/user/opencswap-auto.service` | User systemd unit (`Restart=always`, `RestartSec=30`, `StartLimitIntervalSec=0`) |
| `~/.local/share/plasma/plasmoids/org.xmactahoe.opencode-usage` | Installed Plasma 6 widget (`X-Plasma-API-Minimum-Version: 6.0`) |
| `~/.cache/xmactahoe/opencode-usage.json` | Cached widget payload updated by `ocswap` and `ocswap auto` |
| `OPENCODE_BIN` | Override path to `opencode` executable |

---

## KDE Plasma 6 Taskbar Widget

The `org.xmactahoe.opencode-usage` widget provides:

- **Averaged Taskbar Circle**: Averages the `5-hour`, `Weekly`, and `Monthly` percentages across all Go-enabled accounts and displays the highest average (`<70%` green, `70–84%` yellow, `>=85%` red), plus a green dot when `opencswap-auto.service` is active.
- **Multi-Account Popup**:
  - Header with overall average gauge, **`Auto ON/OFF`** service toggle pill, and **`Refresh`** button
  - Toolbar with **`+ Login`** (starts OAuth device flow, opens browser, shows device code, auto-polls until connected), **`+ Key`**, **`Sync`**, and **`Best`** (switch to highest-headroom account)
  - Scrollable list of **all added accounts**, each displaying its **5-hour**, **Weekly**, and **Monthly** circular gauges, reset countdowns, `ACTIVE` / `PAUSED` / `RE-LOGIN` badges, and **`Use`**, **Pause/Enable**, and **Remove** actions.

---

## CLI Reference

```text
ocswap list                       list managed accounts & 5h/7d/30d gauges
ocswap status                     show active account & auto-switch service status
ocswap login                      sign in to a new OpenCode account (OAuth device)
ocswap add                        capture/sync existing OpenCode credentials
ocswap add-key [KEY|-]            connect an OpenCode Console API key
ocswap switch                     rotate to the next enabled account
ocswap switch <num|email|alias>   switch to a specific account
ocswap switch --strategy best     switch to the account with most headroom
ocswap switch --strategy next-available
ocswap remove <num|email|alias>   remove from opencswap and OpenCode (--keep-in-opencode)
ocswap disable <num|email|alias>  hold an account out of auto-rotation
ocswap enable <num|email|alias>   return an account to auto-rotation
ocswap alias <num|email> <name>   set a short display alias (--unset to clear)
ocswap swap <a> <b>               swap two accounts' slot numbers
ocswap move <a> <slot>            move an account to a specific slot
ocswap auto                       run the continuous auto-switch loop
ocswap service [install|uninstall|status|start|stop|restart|toggle|logs]
ocswap config [list|get|set|unset|path]
ocswap export <path>              export account backups to JSON
ocswap import <path>              import account backups from JSON (--force)
ocswap widget-data [--refresh]    output Plasma widget JSON payload
ocswap purge                      delete all opencswap state and backups
```

## Configuration (`ocswap config`)

Settings live in `~/.local/share/opencswap/settings.json`:

| Key | Default | Range / Choices | Description |
| --- | --- | --- | --- |
| `autoswitch.threshold` | `90` | `50`–`99.9` | Binding `5h`/`7d`/`30d` utilization % that triggers a switch |
| `autoswitch.intervalSeconds` | `60` | `15`–`3600` | Loop evaluation interval in seconds |
| `autoswitch.cooldownSeconds` | `300` | `0`–`86400` | Minimum seconds between proactive switches (bypassed at 100% / failover) |
| `autoswitch.hysteresisPct` | `10` | `0`–`50` | Minimum headroom lead required on target account |
| `autoswitch.strategy` | `best` | `best`, `consume-first` | Pick most remaining quota (`best`) or soonest weekly reset (`consume-first`) |
| `autoswitch.includeApiKeyAccounts` | `false` | `true`, `false` | Allow failover onto API-key accounts as a last resort |
| `autoswitch.unhealthyTicks` | `3` | `1`–`100` | Consecutive failed active polls before failover |

Example:

```bash
ocswap config set autoswitch.threshold 85
ocswap config set autoswitch.strategy consume-first
```

---

## Development & Tests

```bash
uv run --with pytest pytest -v
```

## Troubleshooting

- **Check daemon logs**: `ocswap service logs` (or `journalctl --user -u opencswap-auto.service -f`)
- **Verify linger survives logout/reboot**: `loginctl show-user "$USER" -p Linger` (should print `Linger=yes`)
- **Check OpenCode local server**: `systemctl --user status opencode-serve.service`
- **Reload Plasma widget after edits**: `kpackagetool6 --type Plasma/Applet --upgrade ./plasmoid/org.xmactahoe.opencode-usage && systemctl --user restart plasma-plasmashell.service`
