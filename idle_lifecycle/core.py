"""Cross-platform idle lifecycle state machine."""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import platforms
from .lockutil import FileLock

DEFAULT_UPDATE = {
    "enabled": True,
    "interval_seconds": 600,
    "branch": "main",
    "remote": "origin",
    "repo_url": "",
}

DEFAULTS = {
    "enabled": True,
    "poll_seconds": 5,
    "active_threshold_seconds": 15,
    "idle_timeout_seconds": 1200,
    "idle_source": "auto",
    "idle_command": None,
    "update": dict(DEFAULT_UPDATE),
    "apps": [],
}

IDLE_SOURCES = {"auto", "hid", "command", "none", "disabled", "never"}
_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_REMOTE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


class ConfigError(ValueError):
    pass


def _number(value, name: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be a number")
    number = float(value)
    if not (minimum <= number <= maximum):
        raise ConfigError(f"{name} must be between {minimum:g} and {maximum:g}")
    return number


def _argv(value, name: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(x, str) and x for x in value):
        raise ConfigError(f"{name} must be a non-empty list of strings")
    return list(value)


def validate_config(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ConfigError("config root must be a JSON object")
    cfg = copy.deepcopy(DEFAULTS)
    if "enabled" in data:
        if not isinstance(data["enabled"], bool):
            raise ConfigError("enabled must be a boolean")
        cfg["enabled"] = data["enabled"]

    active = _number(data.get("active_threshold_seconds", DEFAULTS["active_threshold_seconds"]),
                     "active_threshold_seconds", 1, 3600)
    poll = _number(data.get("poll_seconds", DEFAULTS["poll_seconds"]), "poll_seconds", 1, 300)
    timeout = _number(data.get("idle_timeout_seconds", DEFAULTS["idle_timeout_seconds"]),
                      "idle_timeout_seconds", 2, 14 * 86400)
    if timeout <= active:
        raise ConfigError("idle_timeout_seconds must be greater than active_threshold_seconds")
    if poll > active:
        raise ConfigError("poll_seconds must not exceed active_threshold_seconds")
    cfg.update(poll_seconds=float(poll), active_threshold_seconds=float(active),
               idle_timeout_seconds=float(timeout))

    source = data.get("idle_source", DEFAULTS["idle_source"])
    if not isinstance(source, str) or source.lower() not in IDLE_SOURCES:
        raise ConfigError("idle_source must be one of: auto, hid, command, none")
    source = source.lower()
    cfg["idle_source"] = source
    command = data.get("idle_command")
    if command is not None:
        if isinstance(command, str):
            if not command.strip():
                raise ConfigError("idle_command must not be empty")
        elif isinstance(command, list):
            command = _argv(command, "idle_command")
        else:
            raise ConfigError("idle_command must be a string or list of strings")
    if source == "command" and not command:
        raise ConfigError("idle_source=command requires idle_command")
    cfg["idle_command"] = command

    if "update" in data:
        upd = data["update"]
        if not isinstance(upd, dict):
            raise ConfigError("update must be an object")
    else:
        upd = {}
    out_upd = dict(DEFAULT_UPDATE)
    if "enabled" in upd:
        if not isinstance(upd["enabled"], bool):
            raise ConfigError("update.enabled must be a boolean")
        out_upd["enabled"] = upd["enabled"]
    out_upd["interval_seconds"] = _number(
        upd.get("interval_seconds", DEFAULT_UPDATE["interval_seconds"]),
        "update.interval_seconds", 30, 86400)
    branch = upd.get("branch", "main")
    remote = upd.get("remote", "origin")
    if not isinstance(branch, str) or not _BRANCH_RE.match(branch) or ".." in branch or branch.startswith(("-", "/")):
        raise ConfigError("update.branch is not a valid branch name")
    if not isinstance(remote, str) or not _REMOTE_RE.match(remote) or remote.startswith("-"):
        raise ConfigError("update.remote is not a valid remote name")
    out_upd["branch"] = branch
    out_upd["remote"] = remote
    repo_url = upd.get("repo_url", "")
    if not isinstance(repo_url, str):
        raise ConfigError("update.repo_url must be a string")
    out_upd["repo_url"] = repo_url.strip()
    cfg["update"] = out_upd

    apps = data.get("apps", [])
    if not isinstance(apps, list) or len(apps) > 100:
        raise ConfigError("apps must be a list")
    clean_apps = []
    for index, app in enumerate(apps):
        if not isinstance(app, dict):
            raise ConfigError(f"apps[{index}] must be an object")
        name = app.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"apps[{index}].name must be a non-empty string")
        matches = app.get("match", [])
        if not isinstance(matches, list) or not all(isinstance(x, str) and x for x in matches):
            raise ConfigError(f"apps[{index}].match must be a list of strings")
        entry = {"name": name.strip(), "match": list(matches)}
        entry["launch"] = _argv(app.get("launch"), f"apps[{index}].launch")
        entry["quit"] = _argv(app.get("quit"), f"apps[{index}].quit")
        clean_apps.append(entry)
    cfg["apps"] = clean_apps
    return cfg


def load_config(path: Path, fallback: dict | None = None) -> dict:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        if fallback is not None:
            return fallback
        raise ConfigError(f"config not found: {path}")
    except OSError as exc:
        if fallback is not None:
            return fallback
        raise ConfigError(f"cannot read config: {exc}")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        if fallback is not None:
            return fallback
        raise ConfigError(f"invalid JSON: {exc}")
    try:
        return validate_config(data)
    except ConfigError:
        if fallback is not None:
            return fallback
        raise


def chmod_fd(fd: int, mode: int) -> None:
    """Restrict an open temp file; os.fchmod does not exist on Windows (ACLs apply there)."""
    fchmod = getattr(os, "fchmod", None)
    if fchmod is not None:
        fchmod(fd, mode)


def write_config(path: Path, cfg: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=str(path.parent))
    try:
        chmod_fd(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(validate_config(cfg), fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def read_raw_config(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ConfigError("config root must be a JSON object")
    return data


def save_default_config(path: Path) -> None:
    write_config(path, platforms.default_config())


class Lifecycle:
    def __init__(self, config: dict, state_path: Path, log: Callable[[str], None],
                 dry_run: bool = False):
        self.cfg = config
        self.state_path = Path(state_path)
        self.state_dir = self.state_path.parent
        self.request_path = self.state_dir / "request.json"
        self.log = log
        self.dry_run = dry_run

    # -- state persistence --------------------------------------------------
    def load_state(self) -> tuple[dict, bool]:
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            state = json.loads(raw)
        except FileNotFoundError:
            return {"mode": "warm", "last_wake": None, "last_quit": None}, False
        except (OSError, ValueError) as exc:
            self._quarantine_state(f"unreadable ({exc})")
            return {"mode": "warm", "last_wake": None, "last_quit": None}, False
        if not isinstance(state, dict) or state.get("mode") not in ("warm", "cold"):
            self._quarantine_state("invalid structure")
            return {"mode": "warm", "last_wake": None, "last_quit": None}, False
        return state, True

    def _quarantine_state(self, reason: str) -> None:
        self.log(f"state file invalid: {reason}; starting from defaults")
        if self.dry_run:
            return
        try:
            bad = self.state_path.with_name(self.state_path.name + ".corrupt")
            os.replace(self.state_path, bad)
        except OSError:
            pass

    def save_state(self, state: dict) -> None:
        if self.dry_run:
            return
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(self.state_dir))
        try:
            chmod_fd(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2)
                fh.write("\n")
                fh.flush()
            os.replace(tmp, self.state_path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    # -- manual requests from dashboard ------------------------------------
    def consume_request(self) -> str | None:
        try:
            data = json.loads(self.request_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            data = None
        if not self.dry_run:
            try:
                self.request_path.unlink(missing_ok=True)
            except OSError:
                pass
        if isinstance(data, dict) and data.get("action") in ("wake", "quit"):
            return data["action"]
        return None

    # -- actions ------------------------------------------------------------
    def apps(self) -> list[dict]:
        apps = self.cfg.get("apps") or []
        return [a for a in apps if isinstance(a, dict)]

    def summary(self) -> str:
        try:
            return ", ".join(
                f"{a.get('name', '?')}={'up' if platforms.is_running(a) else 'down'}"
                for a in self.apps()
            ) or "(no apps configured)"
        except platforms.PlatformError as exc:
            return f"(process check failed: {exc})"

    def wake(self) -> list[str]:
        launched: list[str] = []
        apps = self.apps()
        if not apps:
            self.log("wake: no apps configured")
            return launched
        for app in apps:
            try:
                if platforms.is_running(app):
                    continue
            except platforms.PlatformError as exc:
                self.log(f"wake skipped: {exc}")
                return launched
            if self.dry_run:
                self.log(f"DRY-RUN would launch {app.get('name')}")
                launched.append(app.get("name"))
                continue
            ok, msg = platforms.launch(app)
            if ok:
                self.log(f"launched {app.get('name')} in background")
                launched.append(app.get("name"))
            else:
                self.log(f"launch failed for {app.get('name')}: {msg}")
        platforms.clear_process_cache()
        return launched

    def sleep_quit(self) -> dict:
        """Quit configured apps gracefully. Returns {'quit': [...], 'guarded': [...], 'left': [...]}."""
        result = {"quit": [], "guarded": [], "left": []}
        try:
            owners = platforms.guard_owners()
        except Exception:
            owners = None
        if owners is None:
            # Fail closed: never quit while media/call guard state is unknown.
            running = []
            try:
                running = [a.get("name") for a in self.apps() if platforms.is_running(a)]
            except platforms.PlatformError:
                pass
            if running:
                self.log("guard state unavailable; deferring quit of all running apps")
                result["guarded"] = running
                return result
            owners = set()

        try:
            to_check = [a for a in self.apps() if platforms.is_running(a)]
        except platforms.PlatformError as exc:
            self.log(f"quit skipped: {exc}")
            return result

        quit_candidates = []
        for app in to_check:
            name = app.get("name")
            if platforms.guarded(app, owners):
                self.log(f"skip quitting {name} (media/call/audio assertion active)")
                result["guarded"].append(name)
                continue
            if self.dry_run:
                self.log(f"DRY-RUN would quit {name} gracefully")
                result["quit"].append(name)
                continue
            ok, msg = platforms.quit_app(app)
            if ok:
                result["quit"].append(name)
            else:
                self.log(f"quit request failed for {name}: {msg}")
            quit_candidates.append(app)

        if self.dry_run or not quit_candidates:
            return result
        time.sleep(2)
        platforms.clear_process_cache()
        for app in quit_candidates:
            try:
                if platforms.is_running(app):
                    self.log(f"still running after graceful quit: {app.get('name')} (left alone)")
                    result["left"].append(app.get("name"))
            except platforms.PlatformError:
                pass
        return result

    # -- main tick ----------------------------------------------------------
    def _tick_locked(self) -> str:
        now = time.time()
        timeout = float(self.cfg.get("idle_timeout_seconds", DEFAULTS["idle_timeout_seconds"]))
        active_threshold = float(self.cfg.get("active_threshold_seconds", DEFAULTS["active_threshold_seconds"]))
        state, existed = self.load_state()
        mode = state.get("mode", "warm")

        request = self.consume_request()
        if request == "wake":
            self.log("manual request: wake")
            self.wake()
            state.update(mode="warm", last_wake=datetime.now().astimezone().isoformat(timespec="seconds"))
            self.save_state(state)
            return "manual-wake"
        if request == "quit":
            self.log("manual request: quit")
            res = self.sleep_quit()
            state.update(mode="cold", last_quit=datetime.now().astimezone().isoformat(timespec="seconds"))
            self.save_state(state)
            return "manual-quit"

        if not self.cfg.get("enabled", True):
            return "disabled"

        idle = platforms.idle_seconds(self.cfg)
        if idle is None:
            return "no-idle-source"

        if not existed:
            if idle <= active_threshold:
                self.log(f"input detected (idle={idle:.0f}s): waking GUI apps")
                self.wake()
                state.update(mode="warm", last_wake=datetime.now().astimezone().isoformat(timespec="seconds"))
                state.pop("guard_retry_at", None)
                self.save_state(state)
                return "woke"
            if idle < timeout:
                # Recently active before startup: do not launch without observing input.
                state.update(mode="warm")
                self.save_state(state)
                return "warm"
            # Expired fresh state: take one quit pass without launching.
            self.log(f"idle timeout reached (idle={idle:.0f}s >= {timeout:.0f}s): quitting GUI apps")
            res = self.sleep_quit()
            if res["guarded"]:
                state["guard_retry_at"] = now + 60
                self.save_state(state)
                return "guarded"
            state.update(mode="cold", last_quit=datetime.now().astimezone().isoformat(timespec="seconds"))
            self.save_state(state)
            return "quit"

        if mode == "cold":
            if idle <= active_threshold:
                self.log(f"input detected (idle={idle:.0f}s): waking GUI apps")
                self.wake()
                state.update(mode="warm", last_wake=datetime.now().astimezone().isoformat(timespec="seconds"))
                state.pop("guard_retry_at", None)
                self.save_state(state)
                return "woke"
            return "cold"

        # warm
        if idle >= timeout:
            retry_at = float(state.get("guard_retry_at") or 0)
            if retry_at and now < retry_at:
                return "guarded-wait"
            self.log(f"idle timeout reached (idle={idle:.0f}s >= {timeout:.0f}s): quitting GUI apps")
            res = self.sleep_quit()
            if res["guarded"]:
                state["guard_retry_at"] = now + 60
                self.save_state(state)
                return "guarded"
            state.update(mode="cold", last_quit=datetime.now().astimezone().isoformat(timespec="seconds"))
            state.pop("guard_retry_at", None)
            self.save_state(state)
            return "quit"

        if state.get("guard_retry_at"):
            state.pop("guard_retry_at", None)
            self.save_state(state)
        return "warm"

    def tick(self) -> str:
        lock = FileLock(self.state_dir / "state.lock")
        if not lock.acquire(blocking=False):
            return "busy"
        try:
            return self._tick_locked()
        finally:
            lock.release()

    def tick_safe(self) -> str:
        try:
            return self.tick()
        except Exception as exc:
            self.log(f"tick error: {exc}")
            return "error"
