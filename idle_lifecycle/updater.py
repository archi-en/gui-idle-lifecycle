"""Self-update from the managed git checkout (fast-forward only)."""
from __future__ import annotations

import subprocess
from pathlib import Path


def _git(repo: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=timeout,
    )


def check_and_update(repo_dir: Path, update_cfg: dict, log) -> bool:
    """Fetch and fast-forward to remote branch. Returns True if HEAD changed."""
    if not repo_dir or not (repo_dir / ".git").exists():
        return False
    remote = str(update_cfg.get("remote", "origin"))
    branch = str(update_cfg.get("branch", "main"))
    try:
        fetch = _git(repo_dir, "fetch", "--quiet", remote, branch, timeout=90)
        if fetch.returncode != 0:
            log(f"update: git fetch failed: {(fetch.stderr or '').strip()[:200]}")
            return False
        head = _git(repo_dir, "rev-parse", "HEAD")
        target = _git(repo_dir, "rev-parse", f"{remote}/{branch}")
        if head.returncode != 0 or target.returncode != 0:
            return False
        old = head.stdout.strip()
        new = target.stdout.strip()
        if not new or old == new:
            return False
        if _git(repo_dir, "status", "--porcelain").stdout.strip():
            log("update: local changes in managed checkout; skipping update")
            return False
        ancestor = _git(repo_dir, "merge-base", "--is-ancestor", old, new)
        if ancestor.returncode != 0:
            log("update: remote branch is not a fast-forward of local HEAD; skipping")
            return False
        merged = _git(repo_dir, "merge", "--ff-only", new)
        if merged.returncode != 0:
            log(f"update: fast-forward failed: {(merged.stderr or '').strip()[:200]}")
            return False
        log(f"update: fast-forwarded {old[:8]} -> {new[:8]}")
        return True
    except subprocess.TimeoutExpired:
        log("update: git operation timed out")
        return False
    except Exception as exc:
        log(f"update: error: {exc}")
        return False
