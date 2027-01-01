"""Atomic, versioned self-update from a managed git mirror checkout."""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

from .core import chmod_fd

GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "never",
    "LC_ALL": "C",
}
CRED_RE = re.compile(r"(https?://)[^/@\s]+@")
KEEP_RELEASES = 3

BOOTSTRAP = '''#!/usr/bin/env python3
"""Stable launcher; resolves the active release from current.json."""
import json
import sys
from pathlib import Path

state = Path(__file__).resolve().parent
try:
    release = json.loads((state / "current.json").read_text(encoding="utf-8"))["release"]
except Exception:
    release = "app"
target = (state / release).resolve()
if state not in target.parents and target != state:
    raise SystemExit("invalid release path")
if not (target / "idle_lifecycle").is_dir():
    raise SystemExit("no installed release")
sys.path.insert(0, str(target))
from idle_lifecycle.cli import main

if __name__ == "__main__":
    sys.exit(main())
'''


def _redact(text: str) -> str:
    return CRED_RE.sub(r"\1***@", (text or "").strip())[:200]


def _normalize_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    return url.lower()


def _git(repo: Path, *args: str, timeout: int = 60, binary: bool = False) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update(GIT_ENV)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=not binary, timeout=timeout,
        stdin=subprocess.DEVNULL, env=env,
    )


def ensure_bootstrap(state_dir: Path) -> Path:
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = state_dir / "bootstrap.py"
    if not path.exists():
        path.write_text(BOOTSTRAP, encoding="utf-8")
        try:
            os.chmod(path, 0o755)
        except OSError:
            pass
    return path


def read_current(state_dir: Path) -> dict:
    try:
        data = json.loads((Path(state_dir) / "current.json").read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("commit"), str) and isinstance(data.get("release"), str):
            return data
    except Exception:
        pass
    return {}


def read_current_commit(state_dir: Path) -> str | None:
    data = read_current(state_dir)
    return data.get("commit")


def _atomic_write_json(path: Path, data: dict, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(path.parent))
    try:
        chmod_fd(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _safe_extract_zip(data: bytes, dest: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        for info in zf.infolist():
            name = info.filename
            if name.startswith("/") or ".." in Path(name).parts or (len(name) > 1 and name[1] == ":"):
                raise ValueError("unsafe path in archive")
            target = dest / name
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as source, target.open("wb") as out:
                shutil.copyfileobj(source, out)


def _validate_release(stage: Path, python: str) -> tuple[bool, str]:
    if not (stage / "run_idle_lifecycle.py").is_file() or not (stage / "idle_lifecycle").is_dir():
        return False, "release is missing launcher or package"
    try:
        r = subprocess.run(
            [python, str(stage / "run_idle_lifecycle.py"), "--version"],
            capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        return False, f"validation failed to run: {exc}"
    if r.returncode != 0:
        return False, f"validation exit {r.returncode}: {_redact(r.stderr or r.stdout)}"
    if not (r.stdout or "").strip():
        return False, "validation produced no version output"
    return True, "ok"


def deploy_release(state_dir: Path, repo_dir: Path, commit: str, log,
                   python: str | None = None, keep: int = KEEP_RELEASES) -> bool:
    """Extract commit from the mirror checkout into a new release directory, validate it,
    then atomically switch current.json. Keeps previous releases for rollback."""
    state_dir = Path(state_dir)
    repo_dir = Path(repo_dir)
    python = python or sys.executable
    try:
        archive = _git(repo_dir, "archive", "--format=zip", commit, timeout=120, binary=True)
    except subprocess.TimeoutExpired:
        log("update: git archive timed out")
        return False
    if archive.returncode != 0:
        log(f"update: git archive failed: {_redact((archive.stderr or b'').decode('utf-8', 'replace'))}")
        return False

    releases = state_dir / "releases"
    releases.mkdir(parents=True, exist_ok=True, mode=0o700)
    release_name = f"{time.strftime('%Y%m%d-%H%M%S')}-{commit[:12]}"
    stage = releases / f".tmp-{release_name}-{uuid.uuid4().hex[:6]}"
    try:
        stage.mkdir(mode=0o700)
        _safe_extract_zip(archive.stdout, stage)
        (stage / "RELEASE_COMMIT").write_text(commit + "\n", encoding="utf-8")
        ok, message = _validate_release(stage, python)
        if not ok:
            log(f"update: new release failed validation: {message}")
            shutil.rmtree(stage, ignore_errors=True)
            return False
        final = releases / release_name
        if final.exists():
            shutil.rmtree(stage, ignore_errors=True)
            return False
        os.replace(stage, final)
    except Exception as exc:
        log(f"update: staging failed: {exc}")
        shutil.rmtree(stage, ignore_errors=True)
        return False

    current = {"commit": commit, "release": f"releases/{release_name}",
               "updated_at": int(time.time())}
    try:
        ensure_bootstrap(state_dir)
        _atomic_write_json(state_dir / "current.json", current)
    except OSError as exc:
        log(f"update: failed to activate release: {exc}")
        return False
    _prune_releases(releases, release_name, keep)
    return True


def _prune_releases(releases: Path, keep_name: str, keep: int) -> None:
    try:
        entries = sorted([p for p in releases.iterdir() if p.is_dir() and not p.name.startswith(".")],
                         key=lambda p: p.name, reverse=True)
        kept = 0
        for entry in entries:
            if entry.name == keep_name or kept < keep:
                kept += 1
                continue
            shutil.rmtree(entry, ignore_errors=True)
    except OSError:
        pass


def initial_deploy(state_dir: Path, repo_dir: Path, log, python: str | None = None,
                   force: bool = False) -> bool:
    """Used by installers: deploy the mirror checkout's current HEAD."""
    try:
        head = _git(repo_dir, "rev-parse", "HEAD")
        if head.returncode != 0:
            log("sync: cannot resolve repository HEAD")
            return False
        commit = head.stdout.strip()
    except Exception as exc:
        log(f"sync: error: {exc}")
        return False
    current_commit = read_current_commit(state_dir)
    bootstrap = Path(state_dir) / "bootstrap.py"
    if current_commit == commit and bootstrap.exists() and not force:
        return True
    return deploy_release(state_dir, repo_dir, commit, log, python=python)


def check_and_update(repo_dir: Path, update_cfg: dict, log, state_dir: Path | None = None,
                     python: str | None = None) -> bool:
    """Fetch mirror repo and switch to a validated newer release. Returns True if updated."""
    if state_dir is None:
        return False
    repo_dir = Path(repo_dir)
    state_dir = Path(state_dir)
    if not (repo_dir / ".git").exists() or not (state_dir / "current.json").exists():
        return False
    remote = str(update_cfg.get("remote", "origin"))
    branch = str(update_cfg.get("branch", "main"))
    if not re.match(r"^[A-Za-z0-9._-]+$", remote) or not re.match(r"^[A-Za-z0-9._/-]+$", branch) \
            or ".." in branch or branch.startswith(("-", "/")):
        log("update: invalid remote or branch name in config")
        return False

    expected_url = update_cfg.get("repo_url") or ""
    if expected_url:
        try:
            url_r = _git(repo_dir, "remote", "get-url", remote)
            if url_r.returncode != 0 or _normalize_url(url_r.stdout) != _normalize_url(expected_url):
                log("update: configured remote URL does not match update.repo_url; skipping")
                return False
        except Exception:
            log("update: cannot verify remote URL; skipping")
            return False

    try:
        refspec = f"refs/heads/{branch}:refs/remotes/{remote}/{branch}"
        fetch = _git(repo_dir, "fetch", "--quiet", "--no-tags", remote, refspec, timeout=90)
        if fetch.returncode != 0:
            log(f"update: git fetch failed: {_redact(fetch.stderr)}")
            return False
        target_r = _git(repo_dir, "rev-parse", "--verify", f"refs/remotes/{remote}/{branch}^{{commit}}")
        if target_r.returncode != 0:
            log("update: remote branch ref not found after fetch")
            return False
        target = target_r.stdout.strip()
        old = read_current_commit(state_dir)
        if not target or old == target:
            return False
        if old:
            exists = _git(repo_dir, "cat-file", "-e", f"{old}^{{commit}}")
            if exists.returncode == 0:
                ancestor = _git(repo_dir, "merge-base", "--is-ancestor", old, target)
                if ancestor.returncode != 0:
                    log("update: remote branch is not a fast-forward of the current release; skipping")
                    return False
            else:
                log("update: current release commit not found in mirror; skipping")
                return False
        if deploy_release(state_dir, repo_dir, target, log, python=python):
            log(f"update: switched to release {target[:8]}")
            return True
        return False
    except subprocess.TimeoutExpired:
        log("update: git operation timed out")
        return False
    except Exception as exc:
        log(f"update: error: {exc}")
        return False
