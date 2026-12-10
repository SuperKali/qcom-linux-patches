"""Kernel object cache and worktrees for apply checks."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from .layout import REPO_ROOT

CACHE = Path(os.environ.get("QLP_CACHE", REPO_ROOT / ".cache"))
KERNEL_GIT = CACHE / "kernel.git"

# Stable tags and linux-X.Y.y branches, served by GitHub (no kernel.org web endpoints).
DEFAULT_KERNEL_SOURCE = "https://github.com/gregkh/linux.git"


def ls_remote(*args: str, tries: int = 3, timeout: int = 60, wait: float = 10) -> str:
    """git ls-remote, asked again after a timeout or a failure, since one slow answer used to end the run."""
    err = ""
    for n in range(tries):
        try:
            r = subprocess.run(["git", "ls-remote", *args], capture_output=True, text=True, timeout=timeout)
            if r.returncode == 0:
                return r.stdout
            err = r.stderr.strip()[-300:]
        except subprocess.TimeoutExpired:
            err = f"timed out after {timeout} s"
        if n + 1 < tries:
            time.sleep(wait)
    raise RuntimeError(f"git ls-remote {' '.join(args)}: {err}, {tries} tries")


def git(*args: str, cwd: Path | None = None, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def ensure_cache() -> None:
    if not KERNEL_GIT.exists():
        KERNEL_GIT.parent.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", str(KERNEL_GIT))


def fetch_base(source: str | None, ref: str) -> str:
    """Fetch an Armbian-style ref (tag:/branch:/commit:) at depth 1 and return its commit sha."""
    ensure_cache()
    url = source or DEFAULT_KERNEL_SOURCE
    kind, _, name = ref.partition(":")
    local = f"refs/qlp/{kind}/{name}"
    if kind == "tag":
        spec = f"+refs/tags/{name}:{local}"
    elif kind == "branch":
        spec = f"+refs/heads/{name}:{local}"
    elif kind == "commit":
        spec = f"+{name}:{local}"
    else:
        raise ValueError(f"unsupported ref {ref}")
    git("-C", str(KERNEL_GIT), "fetch", "-q", "--depth=1", "--no-tags", url, spec)
    return git("-C", str(KERNEL_GIT), "rev-parse", f"{local}^{{commit}}")


def worktree(name: str, sha: str) -> Path:
    """Clean detached worktree at sha, reused between runs."""
    wt = CACHE / "work" / name
    if (wt / ".git").exists():
        git("checkout", "-q", "--detach", "--force", sha, cwd=wt)
        git("clean", "-q", "-fdx", cwd=wt)
    else:
        wt.parent.mkdir(parents=True, exist_ok=True)
        git("-C", str(KERNEL_GIT), "worktree", "prune")
        git("-C", str(KERNEL_GIT), "worktree", "add", "-q", "--detach", "--force", str(wt), sha)
    return wt
