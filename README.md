# GUI Idle Lifecycle

Input-driven lifecycle manager for desktop GUI apps on macOS, Windows and Linux
(desktop, laptop or headless hosts), with a FastAPI control router for OmniSpace /
OmniWorkbench dashboards.

- On the first keyboard/mouse input after an idle period, launch configured apps in
  the background (without stealing focus).
- After a configurable idle timeout, quit configured apps gracefully (never SIGKILL;
  apps that refuse to quit are left alone and logged). Guarded apps (calls/media via
  macOS power assertions) are skipped while the guard is active and retried later.
- Never touches workers, model servers, web TTY (OmniWorkbench), remote desktop
  services or other background processes - only the `apps` list in the config.
- Periodically checks its managed git mirror and atomically switches to a validated,
  versioned release in `<state>/releases/`, then restarts itself (fast-forward only,
  previous releases kept for rollback).

## Layout

```
idle_lifecycle/          Python package (stdlib only; web.py needs FastAPI)
  web.py                 optional FastAPI router for OmniSpace/OmniWorkbench admin
run_idle_lifecycle.py    launcher for scripts/tests
scripts/                 install/uninstall scripts per OS
tests/                   unit tests (unittest; web tests need fastapi)
docs/OMNISPACE_INTEGRATION.md
```

State directory layout (per user / per service install root):

```
<state>/config.json      user/service config (0600)
<state>/state.json       cold/warm state (0600, atomic replace)
<state>/request.json     dashboard manual actions: {"action":"wake"|"quit"}
<state>/daemon.lock      single-instance daemon lock
<state>/app/             git mirror checkout (never executed directly)
<state>/releases/<...>/  validated extracted releases (current + previous kept)
<state>/current.json     active release pointer (atomic replace)
<state>/bootstrap.py     stable launcher used by launchd / Task / NSSM / systemd
```

## Install per machine

### macOS - per-user LaunchAgent (interactive GUI session)

```sh
./scripts/install_macos.sh
```

Refuses to run as root. Installs `~/Library/LaunchAgents/com.havien.gui-idle-lifecycle.plist`
(`KeepAlive: SuccessfulExit=false`), running:

```
/usr/bin/python3 "<state>/bootstrap.py" --config "<state>/config.json" run
```

- State dir: `~/Library/Application Support/gui-idle-lifecycle/`
- Config: `.../config.json` (created with macOS defaults: Edge, Firefox, Discord)
- Log: `~/Library/Logs/gui-idle-lifecycle.log`
- Uninstall: `./scripts/uninstall_macos.sh [--purge]`

Idle source: `HIDIdleTime` from IOHIDSystem and CoreGraphics combined session state
(the fresher input wins, so Parsec/RustDesk-injected input is treated as activity).

### Windows - Scheduled Task (desktop/RDP, default) or NSSM service (headless)

Task mode (run as the **normal non-elevated** user; files under `%LOCALAPPDATA%`):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1
```

Required for interactive HID idle detection (desktop or RDP session). Stops any
previous task instance before re-registering; restart-on-failure is configured.

Service mode (run **elevated**; NSSM required; files under
`%ProgramData%\gui-idle-lifecycle` with admin-only write ACLs):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -Mode Service
```

NSSM installs `GuiIdleLifecycle` with `AppExit Default Restart` so self-updates
(exit 75) restart the service automatically. NSSM/Windows services run in session 0
and cannot observe interactive keyboard/mouse input, so this mode is for headless
hosts: self-update plus `idle_source: command` custom signals. Use Task mode for
desktop/RDP app wake+sleep.

Uninstall: `scripts\uninstall_windows.ps1 [-Purge]` (stops task/service and waits
before removing).

### Linux - systemd user service

```sh
./scripts/install_linux.sh
```

Refuses root; resolves absolute `python3`; sets unit `DISPLAY`/`XAUTHORITY` from the
installer environment and restarts the unit on reinstall. Uses `xprintidle` for X11
when available. Wayland is detected and treated as unsupported (no false XWayland
idle values) - use `idle_source: command`. Headless hosts without a display or
`xprintidle` get no input source (daemon still runs and self-updates). Uninstall:
`./scripts/uninstall_linux.sh [--purge]`.

## Config (`config.json`)

```json
{
  "enabled": true,
  "poll_seconds": 5,
  "active_threshold_seconds": 15,
  "idle_timeout_seconds": 1200,
  "idle_source": "auto",
  "idle_command": null,
  "update": {
    "enabled": true,
    "interval_seconds": 600,
    "branch": "main",
    "remote": "origin",
    "repo_url": "https://github.com/archi-en/gui-idle-lifecycle"
  },
  "apps": [
    {
      "name": "Firefox",
      "match": ["/Applications/Firefox.app/Contents/MacOS/"],
      "launch": ["/usr/bin/open", "-g", "-b", "org.mozilla.firefox"],
      "quit": ["/usr/bin/osascript", "-e", "tell application id \"org.mozilla.firefox\" to quit"]
    }
  ]
}
```

Validation rules (invalid config is rejected; the daemon logs the error and keeps the
last valid config):

- `0 < active_threshold_seconds < idle_timeout_seconds`, `poll_seconds <= active_threshold_seconds`
- `update` must be an object; `branch`/`remote` must be plain git ref/remote names;
  `repo_url`, when set, must match the mirror's configured remote URL
- `apps[].launch` / `quit` are argv string lists (no shell string); `idle_source=command`
  requires `idle_command` (string runs via shell, list runs directly)
- `enabled: false` pauses actions while the daemon keeps running/self-updating

`idle_source`: `auto` (macOS HID+CG, Windows `GetLastInputInfo`, Linux `xprintidle`),
`hid`, `command`, `none`. Config is re-read every poll.

## CLI

```sh
python3 run_idle_lifecycle.py --config <path> status [--probe]
python3 run_idle_lifecycle.py --config <path> once --dry-run
python3 run_idle_lifecycle.py --config <path> init-config [--force] [--branch B] [--repo-url U] [--idle-source S]
python3 run_idle_lifecycle.py --config <path> update
python3 run_idle_lifecycle.py --config <path> sync-release [--repo DIR] [--force]
python3 run_idle_lifecycle.py --config <path> run [--dry-run] [--no-update]
```

`status` does not execute `idle_command` unless `--probe` is passed.

## Self-update

The managed layout never executes the git checkout: `git fetch` fills a mirror, then
`git archive <commit>` is extracted into `releases/<timestamp>-<sha>`, validated by
running `run_idle_lifecycle.py --version` with the current Python, and only then is
`current.json` atomically replaced. Previous releases are kept (last 3). Non-fast-
forward updates, remote URL mismatch, invalid ref names, dirty/partial staging and
failed validation are rejected without touching the active release. Git runs with
terminal prompts disabled, stdin closed and redacted error logging.

After a successful switch the daemon restarts: POSIX re-execs `bootstrap.py`;
Windows exits with code 75 so Task Scheduler restart-on-failure / NSSM
`AppExit Default Restart` starts the new release. Dashboard-triggered updates are
picked up by the daemon on its next tick via `current.json`.

Supervisor definitions (plist/Task/unit/NSSM registration) are not modified by
self-update; rerun the installer if the launcher contract changes.

## FastAPI / OmniSpace dashboard integration

`idle_lifecycle.web.create_router()` exposes a control router for the existing
OmniSpace / OmniWorkbench FastAPI admin:

- `GET  /status` - mode, idle source/seconds, app running states, update/commit info
- `GET  /logs?lines=N` - redacted tail of the lifecycle log
- `GET  /config`, `PUT /config` - validated read/write of `config.json`
- `POST /actions/{wake|quit}` - queued via `request.json`; daemon applies next tick
- `POST /enabled` - pause/resume (`{"enabled": bool}`)
- `POST /update` - manual fast-forward release check

The daemon still runs in the interactive user session (LaunchAgent / Task); the
dashboard router only touches shared files, so it works even when the FastAPI server
itself runs as a system service without Aqua session access.

See `docs/OMNISPACE_INTEGRATION.md` for the OmniSpace and OmniWorkbench wiring.

## Tests

```sh
python3 -m unittest discover -s tests -v
```
