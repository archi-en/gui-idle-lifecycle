# OmniSpace / OmniWorkbench integration

The lifecycle daemon runs in the user's desktop session (macOS LaunchAgent or
Windows Scheduled Task), because only that session can observe real HID idle and
open/quit GUI apps. The FastAPI admin integrates through shared files in the state
directory:

- macOS: `~/Library/Application Support/gui-idle-lifecycle/`
- Windows Task: `%LOCALAPPDATA%\gui-idle-lifecycle\`
- Windows NSSM service: `%ProgramData%\gui-idle-lifecycle\`
- Linux: `~/.local/state/gui-idle-lifecycle/`

## Mounting the router in an existing FastAPI app

`idle_lifecycle` must be importable by the FastAPI process (add the active release
directory to `sys.path`, install the package, or vendor it). The router has no
dependency on other OmniSpace modules and expects the caller to enforce login.

```python
from pathlib import Path
from fastapi import Depends
from idle_lifecycle.web import IdleLifecycleController, create_router

# OmniSpace FastAPI, inside protected router setup:
controller = IdleLifecycleController(state_dir=Path.home() / "Library/Application Support/gui-idle-lifecycle")
protected_router.include_router(
    create_router(controller=controller),
    dependencies=[Depends(require_login)],
)
```

For Windows NSSM/headless installs point `state_dir` at
`Path(os.environ["ProgramData"]) / "gui-idle-lifecycle"`.

Note: `IdleLifecycleController.status()` does not execute `idle_source=command`
commands; it reports `idle_seconds: null` for that source to keep status polling
cheap/safe.

## OmniWorkbench (Mac) bridge

`backend/routes/idle_lifecycle.py` resolves the active release from
`<state>/current.json` (validating the path stays inside the state directory), adds
the release directory to `sys.path`, imports `idle_lifecycle.web.create_router`, and
mounts it under `/api/admin/idle-lifecycle` behind the existing `require_login`
dependency. If the daemon is not installed it serves an `installed: false` status and
503 for actions. The admin dashboard (`frontend/admin.html`, `frontend/js/admin.js`)
shows mode/state/app states plus pause/resume, wake-now, quit-now, update-check and
log tail.

For tests/dev, override the state directory with `IDLE_LIFECYCLE_STATE`.

## OmniSpace (Windows) outline

In OmniSpace's `backend/main.py`, alongside the other `protected_router` modules:

```python
import os
from pathlib import Path

def _mount_idle_lifecycle():
    try:
        import sys
        state = Path(os.environ.get("IDLE_LIFECYCLE_STATE") or Path(os.environ["ProgramData"]) / "gui-idle-lifecycle")
        rel = json.loads((state / "current.json").read_text())["release"]
        sys.path.insert(0, str((state / rel).resolve()))
        from idle_lifecycle.web import IdleLifecycleController, create_router
        protected_router.include_router(create_router(controller=IdleLifecycleController(state_dir=state)))
    except Exception:
        logger.exception("idle lifecycle router unavailable")
```

Add a matching card in `frontend/admin.html` fetching `/api/admin/idle-lifecycle/status`,
`/actions/wake`, `/actions/quit`, `/enabled`, `/update`. On Windows machines managed
with NSSM, `install_windows.ps1 -Mode Service` registers the daemon as NSSM service
`GuiIdleLifecycle` in `%ProgramData%\gui-idle-lifecycle`; the OmniSpace FastAPI can
then expose that service in its dashboard through the router above (and, if desired,
start/stop/restart it via the existing NSSM endpoints).
