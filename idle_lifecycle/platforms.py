"""OS-specific idle detection, app launch/quit and default config."""
from __future__ import annotations

import ctypes
import glob
import os
import plistlib
import re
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
    r"pid\s+\d+\((.+)\):.*?(PreventUserIdleDisplaySleep|PreventUserIdleSystemSleep|NoIdleSleep).*?named:\s*\"([^\"]*)\""
)


class PlatformError(RuntimeError):
    pass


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


def _linux_wayland() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY")) or os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"


def _linux_xprintidle() -> float | None:
    if _linux_wayland():
        # xprintidle via XWayland does not reflect native Wayland input.
        return None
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
        out = subprocess.run(
            argv, shell=shell, capture_output=True, text=True, timeout=10,
            stdin=subprocess.DEVNULL,
        )
        if out.returncode == 0:
            return float(out.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    return None


def idle_source_available(config: dict) -> bool:
    """Cheap probe without executing configured commands."""
    source = str(config.get("idle_source", "auto")).lower()
    if source in ("none", "disabled", "never"):
        return False
    if source == "command":
        return bool(config.get("idle_command"))
    if source not in ("auto", "hid"):
        return False
    if IS_MAC:
        return True
    if IS_WIN:
        return _win_session_id() != 0
    if IS_LINUX:
        return not _linux_wayland() and bool(os.environ.get("DISPLAY")) and bool(shutil.which("xprintidle"))
    return False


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
            # Session 0 (Windows service / NSSM) cannot observe interactive input.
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

def _linux_processes() -> list[tuple[int, str]] | None:
    procs: list[tuple[int, str]] = []
    try:
        proc = Path("/proc")
        if not proc.is_dir():
            return None
        uid = os.getuid()
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                if entry.stat().st_uid != uid:
                    continue
                exe = os.readlink(entry / "exe")
            except OSError:
                try:
                    exe = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
            procs.append((int(entry.name), exe))
        return procs
    except Exception:
        return None


def list_processes() -> list[tuple[int, str]] | None:
    """Return (pid, executable-or-image-name) pairs for the current user/session, or None on failure."""
    if IS_LINUX:
        return _linux_processes()
    if IS_WIN:
        procs: list[tuple[int, str]] = []
        try:
            args = ["tasklist", "/FO", "CSV", "/NH"]
            sid = _win_session_id()
            if sid is not None:
                args = ["tasklist", "/FI", f"SESSION eq {sid}", "/FO", "CSV", "/NH"]
            r = subprocess.run(args, capture_output=True, text=True, timeout=10)
            if r.returncode != 0:
                return None
            import csv
            for row in csv.reader(r.stdout.splitlines()):
                if len(row) >= 2 and row[1].strip().isdigit():
                    procs.append((int(row[1]), row[0]))
            return procs
        except Exception:
            return None
    procs = []
    try:
        exe = shutil.which("ps") or "/bin/ps"
        r = subprocess.run([exe, "-axo", "uid=,pid=,comm="], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return None
        uid = os.getuid()
        for line in r.stdout.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                if int(parts[0]) != uid:
                    continue
                procs.append((int(parts[1]), parts[2].strip()))
        return procs
    except Exception:
        return None


_proc_cache: tuple[float, list[tuple[int, str]]] | None = None


def _cached_processes(ttl: float) -> list[tuple[int, str]]:
    global _proc_cache
    now = time.time()
    if _proc_cache is None or now - _proc_cache[0] > ttl:
        procs = list_processes()
        if procs is None:
            raise PlatformError("process enumeration failed")
        _proc_cache = (now, procs)
    return _proc_cache[1]


def clear_process_cache() -> None:
    global _proc_cache
    _proc_cache = None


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


def guard_owners() -> set[str] | None:
    """Processes holding sleep/display/media assertions (calls, video playback). macOS only.
    Returns None when the assertion state cannot be determined (caller should fail closed)."""
    if not IS_MAC:
        return set()
    try:
        r = subprocess.run(["/usr/bin/pmset", "-g", "assertions"], capture_output=True, text=True, timeout=5)
        if r.returncode != 0:
            return None
        out = r.stdout
    except Exception:
        return None
    owners: set[str] = set()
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
            proc = subprocess.Popen(
                list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, startupinfo=si, close_fds=True,
                creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
            )
        else:
            import tempfile
            errfile = tempfile.TemporaryFile()
            try:
                proc = subprocess.Popen(
                    list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=errfile, start_new_session=True,
                )
            except Exception:
                errfile.close()
                raise
        try:
            rc = proc.wait(timeout=0.8)
        except subprocess.TimeoutExpired:
            if not IS_WIN:
                errfile.close()
            return True, "started"
        if rc != 0:
            err = ""
            if not IS_WIN:
                try:
                    errfile.seek(0)
                    err = errfile.read(2000).decode("utf-8", "replace").strip()[:200]
                except Exception:
                    pass
            if not IS_WIN:
                errfile.close()
            return False, err or f"exit {rc}"
        if not IS_WIN:
            errfile.close()
        return True, "started"
    except Exception as exc:
        return False, str(exc)


def quit_app(app: dict) -> tuple[bool, str]:
    argv = app.get("quit")
    if not argv:
        return False, "no quit command configured"
    if isinstance(argv, str):
        argv = [argv]
    try:
        r = subprocess.run(list(argv), capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or f"exit {r.returncode}").strip()[:200]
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


def _win_gui_app(name: str, match: str, launch: list[str], quit_process: str) -> dict:
    quit_cmd = (
        f"Get-Process -Name '{quit_process}' -ErrorAction SilentlyContinue | "
        "Where-Object { $_.MainWindowHandle -ne 0 } | "
        "ForEach-Object { [void]$_.CloseMainWindow() }"
    )
    return {
        "name": name,
        "match": [match],
        "launch": launch,
        "quit": ["powershell", "-NoProfile", "-NonInteractive", "-Command", quit_cmd],
    }


def _win_apps() -> list[dict]:
    apps: list[dict] = []

    def add(name: str, match: str, candidates: tuple[str, ...], quit_process: str) -> None:
        exe = _win_find(*candidates)
        if exe:
            apps.append(_win_gui_app(name, match, [exe], quit_process))

    add(
        "Microsoft Edge",
        "msedge.exe",
        (
            r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
            r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        ),
        "msedge",
    )

    add(
        "Google Chrome",
        "chrome.exe",
        (
            r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
            r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
            r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        ),
        "chrome",
    )

    add(
        "Firefox",
        "firefox.exe",
        (
            r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
            r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe",
        ),
        "firefox",
    )

    discord = _win_find(r"%LOCALAPPDATA%\Discord\Update.exe")
    if not discord:
        found = sorted(glob.glob(os.path.expandvars(r"%LOCALAPPDATA%\Discord\app-*\Discord.exe")))
        discord = found[-1] if found else None
    if discord:
        launch = [discord, "--processStart", "Discord.exe"] if discord.lower().endswith("update.exe") else [discord]
        apps.append(_win_gui_app("Discord", "Discord.exe", launch, "Discord"))

    add(
        "KakaoTalk",
        "KakaoTalk.exe",
        (
            r"%ProgramFiles(x86)%\Kakao\KakaoTalk\KakaoTalk.exe",
            r"%ProgramFiles%\Kakao\KakaoTalk\KakaoTalk.exe",
        ),
        "KakaoTalk",
    )

    add(
        "Notion",
        "Notion.exe",
        (
            r"%LOCALAPPDATA%\Programs\Notion\Notion.exe",
            r"%ProgramFiles%\Notion\Notion.exe",
        ),
        "Notion",
    )

    add(
        "Visual Studio Code",
        "Code.exe",
        (
            r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
            r"%ProgramFiles%\Microsoft VS Code\Code.exe",
        ),
        "Code",
    )

    add(
        "Steam",
        "steam.exe",
        (
            r"%ProgramFiles(x86)%\Steam\steam.exe",
            r"%ProgramFiles%\Steam\steam.exe",
        ),
        "steam",
    )

    return apps


def default_config() -> dict:
    cfg = {
        "enabled": True,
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
            "repo_url": "",
        },
        "apps": [],
    }
    if IS_MAC:
        cfg["apps"] = _mac_apps()
    elif IS_WIN:
        cfg["apps"] = _win_apps()
    return cfg
