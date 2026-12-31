"""Cross-platform idle lifecycle state machine."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import platforms

DEFAULTS = {
    "poll_seconds": 5,
    "active_threshold_seconds": 15,
    "idle_timeout_seconds": 1200,
    "idle_source": "auto",
    "idle_command": None,
    "update": {
        "enabled": True,
        "interval_seconds": 600,
        "branch": "main",
        "remote": "origin",
    },
    "apps": [],
}


def load_config(path: Path) -> dict:
    cfg = dict(DEFAULTS)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key, value in data.items():
                if key == "update" and isinstance(value, dict):
                    upd = dict(DEFAULTS["update"])
                    upd.update(value)
                    cfg["update"] = upd
                else:
                    cfg[key] = value
    except FileNotFoundError:
        pass
    except Exception as exc:
        raise SystemExit(f"invalid config {path}: {exc}")
    return cfg


def save_default_config(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(platforms.default_config(), indent=2) + "\n", encoding="utf-8")


class Lifecycle:
    def __init__(self, config: dict, state_path: Path, log: Callable[[str], None],
                 dry_run: bool = False):
        self.cfg = config
        self.state_path = state_path
        self.log = log
        self.dry_run = dry_run

    # -- state persistence --------------------------------------------------
    def load_state(self) -> tuple[dict, bool]:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8")), True
        except Exception:
            return {"mode": "warm", "last_wake": None, "last_quit": None}, False

    def save_state(self, state: dict) -> None:
        if self.dry_run:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_path)

    # -- actions ------------------------------------------------------------
    def apps(self) -> list[dict]:
        apps = self.cfg.get("apps") or []
        return [a for a in apps if isinstance(a, dict)]

    def summary(self) -> str:
        return ", ".join(
            f"{a.get('name', '?')}={'up' if platforms.is_running(a) else 'down'}"
            for a in self.apps()
        ) or "(no apps configured)"

    def wake(self) -> None:
        apps = self.apps()
        if not apps:
            self.log("wake: no apps configured")
            return
        for app in apps:
            if platforms.is_running(app):
                continue
            if self.dry_run:
                self.log(f"DRY-RUN would launch {app.get('name')}")
                continue
            ok, msg = platforms.launch(app)
            if ok:
                self.log(f"launched {app.get('name')} in background")
            else:
                self.log(f"launch failed for {app.get('name')}: {msg}")
        platforms.clear_process_cache()

    def sleep_quit(self) -> None:
        owners = platforms.guard_owners()
        for app in self.apps():
            if not platforms.is_running(app):
                continue
            if platforms.guarded(app, owners):
                self.log(f"skip quitting {app.get('name')} (media/call/audio assertion active)")
                continue
            if self.dry_run:
                self.log(f"DRY-RUN would quit {app.get('name')} gracefully")
                continue
            ok, msg = platforms.quit_app(app)
            if ok:
                self.log(f"quit requested: {app.get('name')}")
            else:
                self.log(f"quit request failed for {app.get('name')}: {msg}")
        if self.dry_run:
            return
        time.sleep(2)
        platforms.clear_process_cache()
        for app in self.apps():
            if platforms.is_running(app):
                self.log(f"still running after graceful quit: {app.get('name')} (left alone)")

    # -- main tick ----------------------------------------------------------
    def tick(self) -> str:
        idle = platforms.idle_seconds(self.cfg)
        state, existed = self.load_state()
        mode = state.get("mode", "warm")
        timeout = float(self.cfg.get("idle_timeout_seconds", DEFAULTS["idle_timeout_seconds"]))
        active_threshold = float(self.cfg.get("active_threshold_seconds", DEFAULTS["active_threshold_seconds"]))

        if idle is None:
            return "no-idle-source"

        if not existed:
            # Fresh state: infer from current idle time.
            mode = "cold" if idle < timeout else "warm"

        if mode == "cold":
            if idle <= active_threshold or (not existed and idle < timeout):
                self.log(f"input detected (idle={idle:.0f}s): waking GUI apps")
                self.wake()
                state.update(mode="warm", last_wake=datetime.now().astimezone().isoformat(timespec="seconds"))
                self.save_state(state)
                return "woke"
            if not existed:
                state["mode"] = "cold"
                self.save_state(state)
            return "cold"
        else:
            if idle >= timeout:
                self.log(f"idle timeout reached (idle={idle:.0f}s >= {timeout:.0f}s): quitting GUI apps")
                self.sleep_quit()
                state.update(mode="cold", last_quit=datetime.now().astimezone().isoformat(timespec="seconds"))
                self.save_state(state)
                return "quit"
            if not existed:
                state["mode"] = "warm"
                self.save_state(state)
            return "warm"

    def tick_safe(self) -> str:
        try:
            return self.tick()
        except Exception as exc:
            self.log(f"tick error: {exc}")
            return "error"
