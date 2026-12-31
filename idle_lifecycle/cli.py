"""Command line entry point for gui-idle-lifecycle."""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__, platforms, updater
from .core import Lifecycle, load_config, save_default_config
from .logutil import make_logger

SERVICE_NAME = "GuiIdleLifecycle"


def _paths(args) -> tuple[Path, Path, Path]:
    state_dir = platforms.default_state_dir()
    config = Path(args.config).expanduser() if args.config else state_dir / "config.json"
    state = Path(args.state).expanduser() if getattr(args, "state", None) else config.parent / "state.json"
    log = Path(args.log).expanduser() if getattr(args, "log", None) else platforms.default_log_path()
    return config, state, log


def _ensure_config(config: Path, log) -> None:
    if not config.exists():
        save_default_config(config)
        log(f"created default config: {config}")


def _repo_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def _daemon_loop(config: Path, state: Path, log, stop_event: threading.Event | None = None,
                 service_mode: bool = False, dry_run: bool = False, no_update: bool = False) -> None:
    stop_event = stop_event or threading.Event()
    _ensure_config(config, log)
    cfg = load_config(config)
    life = Lifecycle(cfg, state, log, dry_run=dry_run)
    log(f"daemon started pid={os.getpid()} config={config} update_enabled={bool(cfg.get('update', {}).get('enabled'))}")
    log(f"status idle_source={cfg.get('idle_source')} apps_configured={len(life.apps())}")
    last_update = 0.0
    while not stop_event.is_set():
        cfg = load_config(config)
        life.cfg = cfg
        life.dry_run = dry_run
        life.tick_safe()

        upd_cfg = cfg.get("update") or {}
        if not no_update and not dry_run and upd_cfg.get("enabled", True):
            interval = max(30.0, float(upd_cfg.get("interval_seconds", 600)))
            now = time.time()
            if now - last_update >= interval:
                last_update = now
                repo = _repo_dir()
                if updater.check_and_update(repo, upd_cfg, log):
                    if service_mode:
                        log("update applied on disk; Windows service continues current process until restarted")
                    else:
                        log("update applied; restarting daemon process")
                        os.execv(sys.executable, [sys.executable] + sys.argv)

        poll = max(1.0, float(life.cfg.get("poll_seconds", 5)))
        stop_event.wait(poll)


def cmd_run(args) -> int:
    config, state, log_path = _paths(args)
    log = make_logger(log_path)
    if args.service:
        from .win_service import run_service
        _ensure_config(config, log)
        run_service(SERVICE_NAME, lambda stop_event: _daemon_loop(
            config, state, log, stop_event=stop_event, service_mode=True
        ))
        return 0
    stop_event = threading.Event()

    def stop(signum, frame):
        log(f"signal {signum} received, exiting")
        stop_event.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    _daemon_loop(config, state, log, stop_event=stop_event, dry_run=args.dry_run, no_update=args.no_update)
    return 0


def cmd_once(args) -> int:
    config, state, log_path = _paths(args)
    log = make_logger(log_path)
    _ensure_config(config, log)
    cfg = load_config(config)
    life = Lifecycle(cfg, state, log, dry_run=args.dry_run)
    outcome = life.tick_safe()
    log(f"status: outcome={outcome} idle={platforms.idle_seconds(cfg)} {life.summary()}")
    return 0


def cmd_status(args) -> int:
    config, state, _ = _paths(args)
    cfg = load_config(config)
    idle = platforms.idle_seconds(cfg)
    try:
        st = json.loads(state.read_text())
        exists = True
    except Exception:
        st, exists = {}, False
    print(f"version={__version__} platform={sys.platform}")
    print(f"config={config}")
    print(f"state={state} exists={exists} {st}")
    print(f"idle_source={cfg.get('idle_source')} idle_seconds={idle}")
    print(f"locked={platforms.screen_locked()} guards={sorted(platforms.guard_owners())}")
    for app in cfg.get("apps") or []:
        print(f"{app.get('name')}: {'running' if platforms.is_running(app) else 'stopped'}")
    print(f"repo={_repo_dir()} update={cfg.get('update')}")
    return 0


def cmd_init_config(args) -> int:
    config, _, _ = _paths(args)
    if config.exists() and not args.force:
        print(f"config already exists: {config} (use --force to overwrite)")
        return 1
    save_default_config(config)
    print(f"wrote default config: {config}")
    return 0


def cmd_update(args) -> int:
    config, _, log_path = _paths(args)
    log = make_logger(log_path)
    cfg = load_config(config)
    upd = cfg.get("update") or {}
    updated = updater.check_and_update(_repo_dir(), upd, log)
    print("updated" if updated else "no update applied")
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
    p_run.add_argument("--service", action="store_true", help="host as Windows service")
    p_run.set_defaults(func=cmd_run)

    p_once = sub.add_parser("once", help="run a single cycle")
    p_once.add_argument("--dry-run", action="store_true")
    p_once.set_defaults(func=cmd_once)

    p_status = sub.add_parser("status", help="show current state")
    p_status.set_defaults(func=cmd_status)

    p_init = sub.add_parser("init-config", help="write platform default config")
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=cmd_init_config)

    p_update = sub.add_parser("update", help="check for updates and fast-forward once")
    p_update.set_defaults(func=cmd_update)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
