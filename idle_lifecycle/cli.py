"""Command line entry point for gui-idle-lifecycle."""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
import traceback
from pathlib import Path

from . import __version__, platforms, updater
from .core import ConfigError, DEFAULTS, Lifecycle, load_config, save_default_config, write_config
from .lockutil import FileLock
from .logutil import make_logger

UPDATE_RESTART_EXIT = 75


def _paths(args) -> tuple[Path, Path, Path]:
    state_dir = platforms.default_state_dir()
    config = Path(args.config).expanduser() if args.config else state_dir / "config.json"
    state = Path(args.state).expanduser() if getattr(args, "state", None) else config.parent / "state.json"
    log = Path(args.log).expanduser() if getattr(args, "log", None) else platforms.default_log_path()
    return config, state, log


def _ensure_config(config: Path, log, persist: bool = True) -> None:
    if not config.exists():
        if persist:
            save_default_config(config)
        log(f"created default config: {config}")


def _repo_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def _managed_repo_dir(state_dir: Path) -> Path | None:
    mirror = state_dir / "app"
    if (mirror / ".git").exists() and (state_dir / "current.json").exists():
        return mirror
    return None


def _safe_load_config(config: Path, last_good: dict | None, log) -> dict | None:
    try:
        return load_config(config)
    except ConfigError as exc:
        if last_good is not None:
            log(f"config error: {exc}; keeping previous config")
            return last_good
        log(f"config error: {exc}")
        return None


def _restart_self(config: Path, log) -> None:
    state_dir = config.parent
    bootstrap = updater.ensure_bootstrap(state_dir)
    argv = [sys.executable, str(bootstrap)] + sys.argv[1:]
    log("restarting daemon process")
    os.execv(sys.executable, argv)


def _daemon_loop(config: Path, log, stop_event: threading.Event, dry_run: bool = False,
                 no_update: bool = False) -> int:
    state_dir = config.parent
    state = config.with_name("state.json")
    _ensure_config(config, log, persist=not dry_run)
    last_good: dict | None = None
    last_update = 0.0
    startup_commit = updater.read_current_commit(state_dir)
    lock = FileLock(state_dir / "daemon.lock")
    if not lock.acquire(blocking=False):
        log("another daemon instance is already running; exiting")
        return 0
    try:
        cfg = _safe_load_config(config, last_good, log)
        if cfg is not None:
            last_good = cfg
            life = Lifecycle(cfg, state, log, dry_run=dry_run)
            log(f"daemon started pid={os.getpid()} config={config} update_enabled={bool(cfg['update']['enabled'])}")
            log(f"status idle_source={cfg.get('idle_source')} apps_configured={len(life.apps())}")
            if not platforms.idle_source_available(cfg):
                log("warning: no usable user-input idle source on this host/configuration; actions will not run")

        while not stop_event.is_set():
            cfg = _safe_load_config(config, last_good, log)
            if cfg is None:
                stop_event.wait(5)
                continue
            last_good = cfg
            life = Lifecycle(cfg, state, log, dry_run=dry_run)
            life.tick_safe()

            if stop_event.is_set():
                break

            # A dashboard-triggered update switches current.json under us.
            if not dry_run:
                active_commit = updater.read_current_commit(state_dir)
                if active_commit and startup_commit and active_commit != startup_commit:
                    log(f"new release active ({active_commit[:8]}); restarting")
                    if platforms.IS_WIN:
                        return UPDATE_RESTART_EXIT
                    _restart_self(config, log)

            upd_cfg = cfg["update"]
            if not no_update and not dry_run and upd_cfg.get("enabled", True):
                interval = max(30.0, float(upd_cfg.get("interval_seconds", 600)))
                now = time.time()
                if now - last_update >= interval:
                    last_update = now
                    mirror = _managed_repo_dir(state_dir)
                    if mirror is not None:
                        if updater.check_and_update(mirror, upd_cfg, log, state_dir=state_dir,
                                                    python=sys.executable):
                            if platforms.IS_WIN:
                                log("update applied; exiting so the service/task supervisor restarts it")
                                return UPDATE_RESTART_EXIT
                            _restart_self(config, log)
                    elif not getattr(_daemon_loop, "_warned_dev", False):
                        log("update: running from an unmanaged checkout; self-update disabled")
                        _daemon_loop._warned_dev = True

            poll = max(1.0, float(cfg.get("poll_seconds", 5)))
            stop_event.wait(poll)
    finally:
        lock.release()
        log("daemon stopped")
    return 0


def cmd_run(args) -> int:
    config, _state, log_path = _paths(args)
    log = make_logger(log_path)
    stop_event = threading.Event()
    received = {"signal": None}

    def stop(signum, frame):
        # Async-signal-safe: only signal the event; logging happens on the main loop.
        received["signal"] = signum
        stop_event.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    result = {"code": 0}

    def target():
        try:
            result["code"] = _daemon_loop(config, log, stop_event, dry_run=args.dry_run,
                                           no_update=args.no_update)
        except BaseException:
            log(f"daemon crashed:\n{traceback.format_exc()}")
            result["code"] = 1

    thread = threading.Thread(target=target, daemon=False)
    thread.start()
    while thread.is_alive():
        thread.join(timeout=0.5)
    if received["signal"] is not None:
        log(f"signal {received['signal']} received, exiting")
    return int(result["code"])


def cmd_once(args) -> int:
    config, state, log_path = _paths(args)
    log = make_logger(log_path)
    if not args.dry_run:
        _ensure_config(config, log)
    try:
        cfg = load_config(config)
    except ConfigError as exc:
        if not args.dry_run:
            log(f"config error: {exc}")
            return 1
        cfg = dict(DEFAULTS, update=dict(DEFAULTS["update"]), apps=[])
    life = Lifecycle(cfg, state, log, dry_run=args.dry_run)
    outcome = life.tick_safe()
    log(f"status: outcome={outcome} idle={platforms.idle_seconds(cfg)} {life.summary()}")
    return 0


def cmd_status(args) -> int:
    config, state, _ = _paths(args)
    try:
        cfg = load_config(config)
    except ConfigError as exc:
        print(f"config error: {exc}")
        return 1
    probe_cfg = cfg
    note = ""
    if str(cfg.get("idle_source", "auto")).lower() == "command" and not args.probe:
        probe_cfg = dict(cfg, idle_source="none")
        note = " (command idle source not executed; use --probe)"
    idle = platforms.idle_seconds(probe_cfg)
    try:
        st = json.loads(state.read_text())
        exists = isinstance(st, dict)
    except Exception:
        st, exists = {}, False
    state_dir = config.parent
    print(f"version={__version__} platform={sys.platform}")
    print(f"config={config}")
    print(f"state={state} exists={exists} {st}")
    print(f"idle_source={cfg.get('idle_source')} available={platforms.idle_source_available(cfg)} idle_seconds={idle}{note}")
    print(f"locked={platforms.screen_locked()} guards={sorted(platforms.guard_owners() or [])}")
    for app in cfg.get("apps") or []:
        try:
            running = platforms.is_running(app)
        except platforms.PlatformError as exc:
            running = f"unknown ({exc})"
        print(f"{app.get('name')}: {'running' if running is True else 'stopped' if running is False else running}")
    mirror = _managed_repo_dir(state_dir)
    print(f"mirror={mirror} current_commit={updater.read_current_commit(state_dir)} update={cfg.get('update')}")
    return 0


def cmd_init_config(args) -> int:
    config, _, _ = _paths(args)
    if config.exists() and not args.force:
        print(f"config already exists: {config} (use --force to overwrite)")
        return 1
    cfg = platforms.default_config()
    if args.branch:
        cfg["update"]["branch"] = args.branch
    if args.repo_url:
        cfg["update"]["repo_url"] = args.repo_url
    if args.idle_source:
        cfg["idle_source"] = args.idle_source
    if args.disabled:
        cfg["enabled"] = False
    try:
        write_config(config, cfg)
    except ConfigError as exc:
        print(f"invalid default config: {exc}")
        return 1
    print(f"wrote default config: {config}")
    return 0


def cmd_update(args) -> int:
    config, _, log_path = _paths(args)
    log = make_logger(log_path)
    try:
        cfg = load_config(config)
    except ConfigError as exc:
        log(f"config error: {exc}")
        return 1
    mirror = _managed_repo_dir(config.parent)
    if mirror is None:
        print("not a managed install (no app mirror/current.json); nothing to do")
        return 0
    updated = updater.check_and_update(mirror, cfg.get("update") or {}, log,
                                       state_dir=config.parent, python=sys.executable)
    print("updated" if updated else "no update applied")
    return 0


def cmd_sync_release(args) -> int:
    config, _, log_path = _paths(args)
    log = make_logger(log_path)
    state_dir = config.parent
    repo = Path(args.repo).expanduser().resolve() if args.repo else _repo_dir()
    if not (repo / ".git").exists():
        log(f"sync: {repo} is not a git checkout")
        return 1
    ok = updater.initial_deploy(state_dir, repo, log, python=sys.executable, force=args.force)
    if not ok:
        log("sync: release deployment failed")
        return 1
    log(f"sync: release {updater.read_current_commit(state_dir)} deployed to {state_dir}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gui-idle-lifecycle")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", help="path to config.json (default: per-user state dir)")
    parser.add_argument("--state", help="path to state.json (default: next to config)")
    parser.add_argument("--log", help="path to log file (default: per-user log path)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="run the daemon loop")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--no-update", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_once = sub.add_parser("once", help="run a single cycle")
    p_once.add_argument("--dry-run", action="store_true")
    p_once.set_defaults(func=cmd_once)

    p_status = sub.add_parser("status", help="show current state")
    p_status.add_argument("--probe", action="store_true", help="execute idle_command for status output")
    p_status.set_defaults(func=cmd_status)

    p_init = sub.add_parser("init-config", help="write platform default config")
    p_init.add_argument("--force", action="store_true")
    p_init.add_argument("--branch")
    p_init.add_argument("--repo-url")
    p_init.add_argument("--idle-source")
    p_init.add_argument("--disabled", action="store_true")
    p_init.set_defaults(func=cmd_init_config)

    p_update = sub.add_parser("update", help="check for updates and switch release once")
    p_update.set_defaults(func=cmd_update)

    p_sync = sub.add_parser("sync-release", help="deploy current mirror HEAD into a managed release")
    p_sync.add_argument("--repo", help="path to git mirror checkout (default: this checkout)")
    p_sync.add_argument("--force", action="store_true")
    p_sync.set_defaults(func=cmd_sync_release)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
