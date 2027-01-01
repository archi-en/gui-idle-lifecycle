"""Optional FastAPI integration: status/config/logs/actions for OmniSpace dashboards.

The lifecycle daemon runs separately in the interactive session; this router
controls it through shared files (config.json, state.json, request.json, log).
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from . import __version__, platforms, updater
from .core import ConfigError, DEFAULTS, Lifecycle, chmod_fd, load_config, read_raw_config, validate_config, write_config

SECRET_RE = re.compile(r"([?&](?:token|resume|pt|key|password|secret)=)[^\s&\"']+", re.IGNORECASE)


def _tail_log(log_path: Path, lines: int) -> str:
    try:
        with log_path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 65536))
            content = fh.read().decode("utf-8", "replace")
        content = "\n".join(content.splitlines()[-lines:])
        return SECRET_RE.sub(r"\1[redacted]", content)
    except OSError:
        return ""


class IdleLifecycleController:
    def __init__(self, state_dir: Path | None = None, config_path: Path | None = None,
                 log_path: Path | None = None):
        self.state_dir = Path(state_dir or platforms.default_state_dir())
        self.config_path = Path(config_path or self.state_dir / "config.json")
        if log_path is not None:
            self.log_path = Path(log_path)
        elif platforms.IS_WIN:
            # Keep daemon and dashboard log paths identical for Task and ProgramData installs.
            self.log_path = self.state_dir / "gui-idle-lifecycle.log"
        else:
            self.log_path = platforms.default_log_path()
        self.state_path = self.state_dir / "state.json"
        self.request_path = self.state_dir / "request.json"

    def _config_status(self) -> tuple[dict | None, str | None]:
        try:
            raw = read_raw_config(self.config_path)
            return validate_config(raw), None
        except FileNotFoundError:
            return dict(DEFAULTS), "config missing"
        except (ConfigError, ValueError, OSError) as exc:
            return None, str(exc)

    def status(self, probe_idle: bool = True) -> dict:
        cfg, error = self._config_status()
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                state = {}
        except Exception:
            state = {}
        idle = None
        if cfg is not None and probe_idle:
            source = str(cfg.get("idle_source", "auto")).lower()
            if source != "command":
                try:
                    idle = platforms.idle_seconds(cfg)
                except Exception:
                    idle = None
        apps = []
        if cfg is not None:
            for app in cfg.get("apps", []):
                running = None
                try:
                    running = platforms.is_running(app)
                except Exception:
                    running = None
                apps.append({"name": app.get("name"), "running": running})
        current = updater.read_current(self.state_dir)
        request = None
        try:
            request = json.loads(self.request_path.read_text(encoding="utf-8"))
        except Exception:
            request = None
        return {
            "version": __version__,
            "installed": self.config_path.exists() or bool(current),
            "config_error": error,
            "enabled": bool(cfg.get("enabled", True)) if cfg else None,
            "idle_source": cfg.get("idle_source") if cfg else None,
            "idle_source_available": platforms.idle_source_available(cfg) if cfg else False,
            "idle_seconds": idle,
            "locked": platforms.screen_locked() if cfg else False,
            "active_threshold_seconds": cfg.get("active_threshold_seconds") if cfg else None,
            "idle_timeout_seconds": cfg.get("idle_timeout_seconds") if cfg else None,
            "poll_seconds": cfg.get("poll_seconds") if cfg else None,
            "mode": state.get("mode"),
            "last_wake": state.get("last_wake"),
            "last_quit": state.get("last_quit"),
            "guard_retry_at": state.get("guard_retry_at"),
            "apps": apps,
            "update": {
                "enabled": (cfg.get("update") or {}).get("enabled") if cfg else None,
                "branch": (cfg.get("update") or {}).get("branch") if cfg else None,
                "interval_seconds": (cfg.get("update") or {}).get("interval_seconds") if cfg else None,
                "current_commit": current.get("commit"),
                "updated_at": current.get("updated_at"),
            },
            "request": request,
            "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

    def logs(self, lines: int = 100) -> str:
        return _tail_log(self.log_path, max(1, min(int(lines), 300)))

    def _write_request(self, action: str) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(prefix=".request-", suffix=".tmp", dir=str(self.state_dir))
        try:
            chmod_fd(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"action": action, "requested_at": int(time.time())}, fh)
            os.replace(tmp, self.request_path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    def request_action(self, action: str) -> dict:
        if action not in ("wake", "quit"):
            raise ValueError("unsupported action")
        if not self.config_path.exists():
            raise FileNotFoundError("config.json is missing")
        self._write_request(action)
        return {"status": "queued", "action": action}

    def get_config(self) -> dict:
        try:
            return read_raw_config(self.config_path)
        except FileNotFoundError:
            return platforms.default_config()
        except (ConfigError, ValueError, OSError) as exc:
            raise ConfigError(str(exc))

    def set_config(self, data: dict) -> dict:
        cfg = validate_config(data)
        write_config(self.config_path, cfg)
        return cfg

    def set_enabled(self, enabled: bool) -> dict:
        if not self.config_path.exists():
            raise FileNotFoundError("config.json is missing")
        try:
            raw = read_raw_config(self.config_path)
        except (ConfigError, ValueError, OSError) as exc:
            raise ConfigError(str(exc))
        raw["enabled"] = bool(enabled)
        cfg = validate_config(raw)
        write_config(self.config_path, cfg)
        return cfg

    def run_update(self) -> dict:
        log_path = self.log_path
        messages: list[str] = []

        def log(msg: str) -> None:
            messages.append(msg)
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {msg}\n")
            except OSError:
                pass

        try:
            cfg = load_config(self.config_path)
        except ConfigError as exc:
            raise ConfigError(str(exc))
        updated = updater.check_and_update(self.state_dir / "app", cfg.get("update") or {}, log,
                                           state_dir=self.state_dir, python=sys.executable)
        return {"updated": updated, "messages": messages,
                "current_commit": updater.read_current_commit(self.state_dir)}


def create_router(prefix: str = "/api/admin/idle-lifecycle", controller: IdleLifecycleController | None = None,
                  dependencies: list | None = None):
    """Build a FastAPI APIRouter. Requires fastapi to be installed."""
    from fastapi import APIRouter, Body, HTTPException, Query

    ctrl = controller or IdleLifecycleController()
    router = APIRouter(prefix=prefix, dependencies=dependencies or [])

    @router.get("/status")
    def status():
        return ctrl.status()

    @router.get("/logs")
    def logs(lines: int = Query(100, ge=1, le=300)):
        return {"content": ctrl.logs(lines)}

    @router.get("/config")
    def get_config():
        try:
            return ctrl.get_config()
        except ConfigError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.put("/config")
    def put_config(payload: dict = Body(...)):
        try:
            return ctrl.set_config(payload)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/actions/{action}")
    def action(action: str):
        try:
            return ctrl.request_action(action)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/enabled")
    def set_enabled(payload: dict = Body(...)):
        if not isinstance(payload.get("enabled"), bool):
            raise HTTPException(status_code=400, detail="enabled must be a boolean")
        try:
            ctrl.set_enabled(payload["enabled"])
            return ctrl.status()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/update")
    def update():
        try:
            return ctrl.run_update()
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router
