"""File-tree sources (ROCKNIX device trees): follow upstream files that we also carry, through a 3-way merge.

base   = the upstream version our copy came from (recorded in sources.lock.yaml, or found once in the file
         history as the version closest to ours)
ours   = the file in our tree after the series
theirs = the upstream file now

A clean merge becomes a commit on top of our series, which the tracker then builds and reviews like a
backport. A conflict is listed for a manual look. The lock moves forward with the pull request.
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

from . import log
from .gitops import git
from .layout import FAMILIES_DIR
from .patchdir import sync

HISTORY = 30  # upstream versions looked at to find the base the first time


def lock_path(family: str) -> Path:
    return FAMILIES_DIR / family / "sources.lock.yaml"


def load_lock(family: str) -> dict:
    p = lock_path(family)
    return (yaml.safe_load(p.read_text()) or {}) if p.exists() else {}


def save_lock(family: str, data: dict) -> Path:
    p = lock_path(family)
    p.write_text("# Upstream versions our copies of followed files are based on. Updated by the tracker with each PR.\n"
                 + yaml.safe_dump(data, sort_keys=True))
    return p


def _github(path: str, params: dict | None = None, raw: bool = False):
    url = f"https://api.github.com/{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    headers = {"accept": "application/vnd.github.raw" if raw else "application/vnd.github+json", "user-agent": "qlp"}
    if os.environ.get("GH_TOKEN"):
        headers["authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
        body = r.read()
    return body.decode(errors="replace") if raw else json.loads(body)


def _slug(repo: str) -> str:
    return repo.split("github.com/")[-1].removesuffix(".git").strip("/")


def history(repo: str, ref: str, path: str) -> list[str]:
    """Upstream commits that touched path, newest first."""
    return [c["sha"] for c in _github(f"repos/{_slug(repo)}/commits", {"path": path, "sha": ref, "per_page": HISTORY})]


def content_at(repo: str, commit: str, path: str) -> str | None:
    try:
        return _github(f"repos/{_slug(repo)}/contents/{path}", {"ref": commit}, raw=True)
    except OSError:
        return None


def _changed(a: str, b: str) -> int:
    return sum(1 for l in difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=0)
               if l[:1] in "+-" and not l.startswith(("+++", "---")))


def find_base(repo: str, ref: str, path: str, ours: str) -> tuple[str, str] | None:
    """The upstream version with the fewest changed lines against ours: our copy most likely started there."""
    best = None
    for commit in history(repo, ref, path):
        text = content_at(repo, commit, path)
        if text is None:
            continue
        n = _changed(text, ours)
        if best is None or n < best[0]:
            best = (n, commit, text)
        if n == 0:
            break
    return (best[1], best[2]) if best else None


def merge(ours: str, base: str, theirs: str) -> tuple[str, int]:
    """git merge-file: returns the merged text and the number of conflicting blocks."""
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            p = Path(tmp) / name
            p.write_text(text)
            paths.append(str(p))
        r = subprocess.run(["git", "merge-file", "-p", "--zdiff3", "-L", "ours", "-L", "base", "-L", "theirs", *paths],
                           capture_output=True, text=True)
    return r.stdout, max(r.returncode, 0)


def follow(source: dict, family: str, work: Path, series: str, env: dict) -> tuple[list[dict], dict]:
    """Returns the changes to propose and the lock entries to record when they land.

    Each change: {name, target, sha (commit on top of series, empty on conflict), status, reason, url, base, theirs}.
    """
    checkout, commit = sync(source["repo"], source.get("ref", "main"), [source["path"]], f"{family}-{source['id']}")
    lock = load_lock(family).get(source["id"], {})
    web = source["repo"].removesuffix(".git")
    changes, records = [], {}
    for p in sorted((checkout / source["path"]).iterdir()):
        if not p.is_file() or not any(fnmatch.fnmatch(p.name, pat) for pat in source.get("include", ["*"])):
            continue
        rel_up = f"{source['path']}/{p.name}"
        target = f"{source['target']}/{p.name}"
        theirs = p.read_text(errors="replace")
        r = subprocess.run(["git", "show", f"{series}:{target}"], cwd=work, capture_output=True, text=True)
        if r.returncode != 0:
            log.info(f"{p.name}: not in our tree, a new board file is out of scope here")
            continue
        ours = r.stdout
        head = history(source["repo"], source.get("ref", "main"), rel_up)[:1]
        now = head[0] if head else commit
        url = f"{web}/blob/{now}/{rel_up}"
        if lock.get(p.name):
            base_commit = lock[p.name]
            base = content_at(source["repo"], base_commit, rel_up)
        else:
            found = find_base(source["repo"], source.get("ref", "main"), rel_up, ours)
            base_commit, base = found if found else ("", None)
            log.info(f"{p.name}: no recorded base, closest upstream version is {base_commit[:10] or 'none'}")
        if base is None:
            changes.append({"name": p.name, "target": target, "sha": "", "status": "maybe", "url": url, "base": "",
                            "theirs": now, "reason": f"no upstream version close to ours, compare {p.name} by hand"})
            continue
        if theirs == base:
            if not lock.get(p.name) and ours != theirs:  # no older upstream version: say so, do not call it in sync
                changes.append({"name": p.name, "target": target, "sha": "", "status": "maybe", "url": url, "base": "",
                                "theirs": now, "reason": f"ours differs from {source['id']} by {_changed(ours, theirs)} lines and "
                                                         f"its history has no older version to merge from, compare once and "
                                                         f"record {now[:10]} as the base in sources.lock.yaml"})
                continue
            records[p.name] = base_commit
            continue
        merged, conflicts = merge(ours, base, theirs)
        if conflicts:
            changes.append({"name": p.name, "target": target, "sha": "", "status": "maybe", "url": url, "base": base_commit,
                            "theirs": now, "reason": f"{source['id']} changed {p.name} since {base_commit[:10]}, "
                                                     f"{conflicts} block(s) conflict with our changes"})
            continue
        if merged == ours:
            records[p.name] = now  # their change is already in ours
            continue
        git("checkout", "-q", "--detach", series, cwd=work)
        (work / target).write_text(merged)
        git("add", target, cwd=work)
        msg = (f"arm64: dts: qcom: {Path(p.name).stem}: sync with {source['id']}\n\n"
               f"Bring in the changes {source['id']} made to {p.name} between {base_commit[:12]} and {now[:12]}, "
               f"merged with our own changes to the file.\n\nLink: {url}")
        subprocess.run(["git", "commit", "-q", "--no-verify", "-F", "-"], input=msg, text=True, cwd=work, check=True, env=env)
        sha = git("rev-parse", "HEAD", cwd=work)
        git("checkout", "-q", "--detach", series, cwd=work)
        changes.append({"name": p.name, "target": target, "sha": sha, "status": "picked", "url": url, "base": base_commit,
                        "theirs": now, "reason": f"{source['id']} changed {p.name} since {base_commit[:10]}, merged cleanly "
                                                 f"with our changes ({_changed(ours, merged)} lines)"})
    log.ok(f"{source['id']}: {sum(1 for c in changes if c['sha'])} file updates to propose, "
           f"{sum(1 for c in changes if not c['sha'])} to compare by hand")
    return changes, records


def synthetic_sha(name: str) -> str:
    return hashlib.sha1(f"filetree:{name}".encode()).hexdigest()
