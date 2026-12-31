# GUI Idle Lifecycle

Input-driven lifecycle manager for desktop GUI apps on macOS, Windows and Linux
(desktop, laptop or headless hosts).

- On the first keyboard/mouse input after an idle period, launch configured apps in
  the background (without stealing focus).
- After a configurable idle timeout, quit configured apps gracefully (never SIGKILL;
  apps that refuse to quit are left alone and logged).
- On macOS, skip quitting apps that hold media/call/audio power assertions.
- Never touches workers, model servers, web TTY (OmniWorkbench), remote desktop
  services or other background processes - only the `apps` list in the config.
- Periodically checks its own managed git checkout and fast-forwards to the latest
  `origin/main` (self-update via re-exec; config and state live outside the checkout).

## Layout

```
idle_lifecycle/          Python package (stdlib only)
run_idle_lifecycle.py    launcher for LaunchAgent / Task Scheduler / systemd / SCM
scripts/                 install/uninstall scripts per OS
tests/                   unit tests (unittest)
```

## Install per machine

The managed checkout lives under the per-user state directory, config and state sit
next to it, and the daemon runs from that checkout so updates apply automatically.

### macOS - per-user LaunchAgent (interactive GUI session)

```sh
./scripts/install_macos.sh
```

Installs `~/Library/LaunchAgents/com.havien.gui-idle-lifecycle.plist` with
`KeepAlive`, running:

```
/usr/bin/python3 "<state>/app/run_idle_lifecycle.py" --config "<state>/config.json" run
```

- State dir: `~/Library/Application Support/gui-idle-lifecycle/`
- Config: `.../config.json` (created with macOS defaults: Edge, Firefox, Discord)
- Log: `~/Library/Logs/gui-idle-lifecycle.log`
- Uninstall: `./scripts/uninstall_macos.sh [--purge]`

Idle source: `HIDIdleTime` from IOHIDSystem and CoreGraphics combined session state
(the fresher input wins, so Parsec/RustDesk-injected input is treated as activity).

### Windows - logon Scheduled Task (desktop / RDP, default) or Service (headless)

Run in an elevated PowerShell from the repo root:

```powershell
# Default: Scheduled Task at user logon (interactive session - required for HID idle)
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1

# Windows Service (session 0; headless boxes / auto-update; cannot see interactive input)
powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1 -Mode Service
```

- Default config: Microsoft Edge, Firefox, Discord (detected install paths)
- State dir: `%LOCALAPPDATA%\gui-idle-lifecycle\`
- Log: `%LOCALAPPDATA%\gui-idle-lifecycle\gui-idle-lifecycle.log`
- Uninstall: `scripts\uninstall_windows.ps1 [-Purge]`

A Windows service runs in session 0 and cannot observe interactive keyboard/mouse
idle, so **use Task mode for desktop/RDP app wake+sleep**; use Service mode only for
headless hosts (self-update + command-based idle source).

### Linux - systemd user service

```sh
./scripts/install_linux.sh
```

Uses `xprintidle` when `DISPLAY` is available; otherwise `idle_source=auto` yields no
input source and the daemon only keeps itself updated. Configure `idle_source: command`
with an `idle_command` that prints seconds since last activity for headless/custom
setups. On a headless host with no GUI apps, set `"apps": []`.

## Config (`config.json`)

```json
{
  "poll_seconds": 5,
  "active_threshold_seconds": 15,
  "idle_timeout_seconds": 1200,
  "idle_source": "auto",
  "idle_command": null,
  "update": {
    "enabled": true,
    "interval_seconds": 600,
    "branch": "main",
    "remote": "origin"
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

- `idle_source`: `auto` (macOS HID+CG, Windows `GetLastInputInfo`, Linux `xprintidle`),
  `command` (uses `idle_command`, prints seconds as a number), `none` (daemon runs and
  self-updates only).
- `apps[].match`: absolute path prefixes on POSIX, or image names (e.g. `msedge.exe`)
  on Windows.
- `apps[].launch` / `apps[].quit`: argv arrays run by the daemon. Apps without `launch`
  are only quit on idle; apps without `quit` are only launched on activity.
- Config is re-read every poll, so edits apply without restart.

## CLI

```sh
python3 run_idle_lifecycle.py --config <path> status
python3 run_idle_lifecycle.py --config <path> once --dry-run
python3 run_idle_lifecycle.py --config <path> init-config [--force]
python3 run_idle_lifecycle.py --config <path> update
python3 run_idle_lifecycle.py --config <path> run [--dry-run] [--no-update]
```

## Self-update

The daemon runs from the managed git checkout (`<state>/app`) and every
`update.interval_seconds` (minimum 30s) runs `git fetch`, checks that the remote branch
is a fast-forward of local `HEAD`, verifies the checkout is clean, and runs
`git merge --ff-only`. On success on macOS/Linux/Task it `execv`s itself so the new
code takes effect immediately. Config (`<state>/config.json`) and state
(`<state>/state.json`) are outside the checkout and survive updates. On a Windows
service the file update is applied on disk and takes effect at the next service start.

## Tests

```sh
python3 -m unittest discover -s tests -v
```
