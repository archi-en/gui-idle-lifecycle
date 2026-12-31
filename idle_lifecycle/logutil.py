from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from threading import Lock

LOG_MAX_BYTES = 1024 * 1024
_lock = Lock()


def _rotate(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            backup = path.with_name(path.name + ".1")
            if backup.exists():
                backup.unlink()
            path.rename(backup)
    except OSError:
        pass


def make_logger(log_path: Path | None = None, echo: bool = True):
    def log(msg: str) -> None:
        line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {msg}"
        with _lock:
            if echo:
                try:
                    print(line, flush=True)
                except Exception:
                    pass
            if log_path is not None:
                try:
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    _rotate(log_path)
                    with log_path.open("a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                except OSError:
                    pass
    return log
