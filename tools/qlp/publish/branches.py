"""The one way the bot writes a branch: start from main as it is now, commit, and push only when the result is new.

A branch that carries a commit from a person is never pushed over. The bot keeps its proposal to itself and says
in the pull request what changed, so the person decides.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

from .. import log
from ..layout import REPO_ROOT

MAIN = "refs/remotes/origin/main"


def git(*args: str) -> str:
    r = subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(log.hide(f"git {' '.join(args)}: {r.stderr.strip()}"))
    return r.stdout.strip()


def _try(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True)


def remote(branch: str) -> str:
    return f"refs/remotes/origin/{branch}"


def fetch_main(push_url: str) -> None:
    """main with its whole history. In a shallow checkout the older main commits look new on every bot branch, and
    their authors would read as people working on it."""
    shallow = _try("rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    git("fetch", "-q", *(["--unshallow"] if shallow else []), push_url, f"+refs/heads/main:{MAIN}")


def fetch(branch: str, push_url: str) -> bool:
    """The branch as it is on GitHub, False when it does not exist."""
    return _try("fetch", "-q", push_url, f"+refs/heads/{branch}:{remote(branch)}").returncode == 0


@contextmanager
def home():
    """Put the checkout back on the commit it started from: later steps of the job, and the post steps of local
    actions, read files from it."""
    head = _try("rev-parse", "HEAD").stdout.strip()
    name = _try("symbolic-ref", "-q", "--short", "HEAD").stdout.strip()
    try:
        yield
    finally:
        if head and _try("rev-parse", "HEAD").stdout.strip() != head:
            _try("reset", "-q", "--hard")
            _try("clean", "-q", "-fd", "--", "families", "decisions")
            r = _try("switch", "-q", name) if name else _try("switch", "-q", "--detach", head)
            if r.returncode != 0:
                log.warn(f"could not go back to {name or head[:12]}: {r.stderr.strip()}")


def start(branch: str, write: dict[Path, bytes]) -> None:
    """Check out a new branch at main and write the files of the proposal.

    main may move during a long run. A branch built on the old commit differs from main in files the bot must not
    touch, such as workflows, and GitHub refuses the push from an app without that permission."""
    if os.environ.get("CI") != "true":
        raise RuntimeError("qlp resets the checkout to main to build a branch and only does that in CI")
    dirty = _try("status", "--porcelain", "--untracked-files=no", "--", ".", ":!families", ":!decisions").stdout.strip()
    if dirty:  # only the files a run writes may be thrown away, never code someone is working on
        raise RuntimeError(f"the checkout has changes outside families/ and decisions/, not resetting it: {dirty[:200]}")
    git("reset", "-q", "--hard")
    git("clean", "-q", "-fd", "--", "families", "decisions")
    git("switch", "-q", "-C", branch, MAIN)
    for f, data in write.items():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)


def staged() -> bool:
    return _try("diff", "--cached", "--quiet").returncode != 0


def people(branch: str) -> list[str]:
    """Authors of the commits the fetched branch adds to main that are not the bot, oldest first."""
    r = _try("log", "--reverse", "--format=%an", f"{MAIN}..{remote(branch)}")
    names = [n for n in r.stdout.splitlines() if n and not n.endswith("[bot]")] if r.returncode == 0 else []
    return list(dict.fromkeys(names))


def proposal() -> str:
    """Short hash of what the checked out branch changes on main."""
    return hashlib.sha256(git("diff", MAIN, "HEAD").encode()).hexdigest()[:16]


def push(branch: str, push_url: str, existing: bool) -> tuple[str, list[str]]:
    """("held", authors) when people committed to the branch, ("same", []) when it already carries this proposal,
    ("pushed", []) after a push. A branch that is only behind main counts as the same, so a merge elsewhere does
    not restart the checks of every open pull request."""
    if fetch(branch, push_url):
        who = people(branch)
        if who:
            return "held", who
        theirs = _try("diff", f"{MAIN}...{remote(branch)}")
        if existing and theirs.returncode == 0 and theirs.stdout.strip() == git("diff", MAIN, "HEAD"):
            return "same", []
    log.info(f"pushing {branch} on main {git('rev-parse', '--short', MAIN)}")
    git("push", "-q", "--force", push_url, f"HEAD:refs/heads/{branch}")
    return "pushed", []
