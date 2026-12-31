"""OS-specific idle detection, app launch/quit and default config."""
from __future__ import annotations

import ctypes
import glob
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

HID_RE = re.compile(r'"HIDIdleTime"\s*=\s*(\d+)')
MAC_ASSERT_RE = re.compile(
    r"pid\s+\d+\(([^)]+)\):.*?(PreventUserIdleDisplaySleep|PreventUserIdleSystemSleep|NoIdleSleep).*?named:\s*\"([^\"]*)\""
)


def default_state_dir() -> Path:
    home = Path.home()
    if IS_MAC:
        return home / "Library/Application Support/gui-idle-lifecycle"
    if IS_WIN:
        base = os.environ.get("LOCALAPPDATA") or str(home / "AppData/Local")
        return Path(base) / "gui-idle-lifecycle"
    base = os.environ.get("XDG_STATE_HOME") or str(home / ".local/state")
    return Path(base) / "gui-idle-lifecycle"


def default_log_path() -> Path:
    home = Path.home()
    if IS_MAC:
        return home / "Library/Logs/gui-idle-lifecycle.log"
    if IS_WIN:
        base = os.environ.get("LOCALAPPDATA") or str(home / "AppData/Local")
        return Path(base) / "gui-idle-lifecycle" / "gui-idle-lifecycle.log"
    base = os.environ.get("XDG_STATE_HOME") or str(home / ".local/state")
    return Path(base) / "gui-idle-lifecycle" / "gui-idle-lifecycle.log"


# ---------------------------------------------------------------- idle sources

def _mac_hid_idle() -> float | None:
    try:
        out = subprocess.run(["/usr/sbin/ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, timeout=5).stdout
        m = HID_RE.search(out)
        if m:
            return int(m.group(1)) / 1_000_000_000.0
    except Exception:
        pass
    return None


def _mac_cg_idle() -> float | None:
    try:
        cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
        cg.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
        # Combined session state includes local HID and remote-desktop injected events.
        return float(cg.CGEventSourceSecondsSinceLastEventType(0, 0xFFFFFFFF))
    except Exception:
        return None


def _win_session_id() -> int | None:
    try:
        sid = ctypes.c_ulong(0)
        kernel32 = ctypes.windll.kernel32
        if kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return None


def _win_hid_idle() -> float | None:
    try:
        from ctypes import wintypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        li = LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(LASTINPUTINFO)
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        if not user32.GetLastInputInfo(ctypes.byref(li)):
            return None
        ticks = kernel32.GetTickCount() & 0xFFFFFFFF
        elapsed_ms = (ticks - int(li.dwTime)) & 0xFFFFFFFF
        return elapsed_ms / 1000.0
    except Exception:
        return None


def _linux_xprintidle() -> float | None:
    exe = shutil.which("xprintidle")
    if not exe or not os.environ.get("DISPLAY"):
        return None
    try:
        out = subprocess.run([exe], capture_output=True, text=True, timeout=5)
        if out.returncode == 0:
            return float(out.stdout.strip()) / 1000.0
    except Exception:
        pass
    return None


def _command_idle(command) -> float | None:
    if not command:
        return None
    if isinstance(command, str):
        argv = command
        shell = True
    else:
        argv = list(command)
        shell = False
    try:
        out = subprocess.run(argv, shell=shell, capture_output=True, text=True, timeout=10)
        if out.returncode == 0:
            return float(out.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    return None


def idle_seconds(config: dict) -> float | None:
    """Seconds since last user input, or None if no usable source on this host."""
    source = str(config.get("idle_source", "auto")).lower()
    if source in ("none", "disabled", "never"):
        return None
    if source == "command":
        return _command_idle(config.get("idle_command"))
    if source not in ("auto", "hid"):
        return None

    if IS_MAC:
        candidates = [x for x in (_mac_hid_idle(), _mac_cg_idle()) if x is not None]
        return min(candidates) if candidates else None
    if IS_WIN:
        if _win_session_id() == 0:
            # Windows services run in session 0 and cannot observe interactive input.
            return None
        return _win_hid_idle()
    if IS_LINUX:
        return _linux_xprintidle()
    return None


def screen_locked() -> bool:
    if not IS_MAC:
        return False
    try:
        raw = subprocess.run(["/usr/sbin/ioreg", "-n", "Root", "-d1", "-a"], capture_output=True, timeout=5).stdout
        data = plistlib.loads(raw)
        for user in data.get("IOConsoleUsers", []) or []:
            if user.get("kCGSSessionOnConsoleKey") and user.get("CGSSessionScreenIsLocked"):
                return True
    except Exception:
        pass
    return False


# ------------------------------------------------------------ process helpers

def list_processes() -> list[tuple[int, str]]:
    """Return (pid, executable-or-image-name) pairs for all processes."""
    procs: list[tuple[int, str]] = []
    if IS_WIN:
        try:
            out = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=10
            ).stdout
            import csv
            for row in csv.reader(out.splitlines()):
                if len(row) >= 2 and row[1].strip().isdigit():
                    procs.append((int(row[1]), row[0]))
        except Exception:
            pass
    else:
        try:
            out = subprocess.run(["/bin/ps", "-axo", "pid=,comm="], capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                parts = stripped.split(None, 1)
                if len(parts) == 2 and parts[0].isdigit():
                    procs.append((int(parts[0]), parts[1].strip()))
        except Exception:
            pass
    return procs


def is_running(app: dict) -> bool:
    patterns = [str(p) for p in (app.get("match") or []) if p]
    if not patterns:
        return False
    procs = _cached_processes(0.5)
    if IS_WIN:
        names = {name.lower() for _, name in procs}
        for pat in patterns:
            low = pat.lower()
            base = os.path.basename(low).replace("\\", "/").split("/")[-1]
            if low in names or base in names:
                return True
        return False
    for _, comm in procs:
        for pat in patterns:
            if pat.startswith("/"):
                if comm.startswith(pat):
                    return True
            elif os.path.basename(comm) == pat:
                return True
    return False


_proc_cache: tuple[float, list[tuple[int, str]]] | None = None


def _cached_processes(ttl: float) -> list[tuple[int, str]]:
    global _proc_cache
    now = time.time()
    if _proc_cache is None or now - _proc_cache[0] > ttl:
        _proc_cache = (now, list_processes())
    return _proc_cache[1]


def clear_process_cache() -> None:
    global _proc_cache
    _proc_cache = None


def guard_owners() -> set[str]:
    """Processes holding sleep/display/media assertions (calls, video playback). macOS only."""
    owners: set[str] = set()
    if not IS_MAC:
        return owners
    try:
        out = subprocess.run(["/usr/bin/pmset", "-g", "assertions"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return owners
    for line in out.splitlines():
        m = MAC_ASSERT_RE.search(line)
        if m and m.group(1) != "powerd":
            owners.add(m.group(1))
    return owners


def guarded(app: dict, owners: set[str]) -> bool:
    if not owners:
        return False
    name = str(app.get("name", ""))
    low_name = name.lower()
    for owner in owners:
        low = owner.lower()
        if "coreaudiod" in low and ("discord" in low_name or "voice" in low_name):
            return True
        if low_name and low_name in low:
            return True
        if "edge" in low_name and "edge" in low:
            return True
        if "firefox" in low_name and "firefox" in low:
            return True
    return False


def launch(app: dict) -> tuple[bool, str]:
    argv = app.get("launch")
    if not argv:
        return False, "no launch command configured"
    if isinstance(argv, str):
        argv = [argv]
    try:
        if IS_WIN:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 7  # SW_SHOWMINNOACTIVE: do not steal focus
            subprocess.Popen(
                list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, startupinfo=si, close_fds=True,
                creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            )
        else:
            subprocess.Popen(
                list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
        return True, "launched"
    except Exception as exc:
        return False, str(exc)


def quit_app(app: dict) -> tuple[bool, str]:
    argv = app.get("quit")
    if not argv:
        return False, "no quit command configured"
    if isinstance(argv, str):
        argv = [argv]
    try:
        r = subprocess.run(list(argv), capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or f"exit {r.returncode}").strip()
        return True, "quit requested"
    except subprocess.TimeoutExpired:
        return False, "quit request timed out"
    except Exception as exc:
        return False, str(exc)


# ------------------------------------------------------------ default config

def _mac_apps() -> list[dict]:
    return [
        {
            "name": "Microsoft Edge",
            "match": ["/Applications/Microsoft Edge.app/Contents/MacOS/"],
            "launch": ["/usr/bin/open", "-g", "-b", "com.microsoft.edgemac"],
            "quit": ["/usr/bin/osascript", "-e", 'tell application id "com.microsoft.edgemac" to quit'],
        },
        {
            "name": "Firefox",
            "match": ["/Applications/Firefox.app/Contents/MacOS/"],
            "launch": ["/usr/bin/open", "-g", "-b", "org.mozilla.firefox"],
            "quit": ["/usr/bin/osascript", "-e", 'tell application id "org.mozilla.firefox" to quit'],
        },
        {
            "name": "Discord",
            "match": ["/Applications/Discord.app/Contents/MacOS/"],
            "launch": ["/usr/bin/open", "-g", "-b", "com.hnc.Discord"],
            "quit": ["/usr/bin/osascript", "-e", 'tell application id "com.hnc.Discord" to quit'],
        },
    ]


def _win_find(*candidates: str) -> str | None:
    for cand in candidates:
        expanded = os.path.expandvars(cand)
        if os.path.isfile(expanded):
            return expanded
    return None


def _win_apps() -> list[dict]:
    apps: list[dict] = []

    edge = _win_find(
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
    )
    if edge:
        apps.append({
            "name": "Microsoft Edge",
            "match": ["msedge.exe"],
            "launch": [edge],
            "quit": ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     "Get-Process -Name 'msedge' -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | ForEach-Object { [void]$_.CloseMainWindow() }"],
        })

    firefox = _win_find(
        r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
        r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe",
    )
    if firefox:
        apps.append({
            "name": "Firefox",
            "match": ["firefox.exe"],
            "launch": [firefox],
            "quit": ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     "Get-Process -Name 'firefox' -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | ForEach-Object { [void]$_.CloseMainWindow() }"],
        })

    discord = _win_find(
        r"%LOCALAPPDATA%\Discord\Update.exe",
        r"%LOCALAPPDATA%\Discord\app-*\Discord.exe",
    )
    if not discord:
        found = sorted(glob.glob(os.path.expandvars(r"%LOCALAPPDATA%\Discord\app-*\Discord.exe")))
        discord = found[-1] if found else None
    if discord:
        launch = [discord, "--processStart", "Discord.exe"] if discord.lower().endswith("update.exe") else [discord]
        apps.append({
            "name": "Discord",
            "match": ["Discord.exe"],
            "launch": launch,
            "quit": ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     "Get-Process -Name 'Discord' -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | ForEach-Object { [void]$_.CloseMainWindow() }"],
        })
    return apps


def default_config() -> dict:
    cfg = {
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
    if IS_MAC:
        cfg["apps"] = _mac_apps()
    elif IS_WIN:
        cfg["apps"] = _win_apps()
    return cfg
