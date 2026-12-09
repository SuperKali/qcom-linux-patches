"""Answers of the AI tasks, kept by what was asked, so the same question never costs a second call.

A key is built from the content of the question: the commit or the changed lines, the curated board profile, the
prompts and the model settings. Things that change without changing the question stay out of it: the kernel tag
we sit on, the line numbers and context lines of a hunk, the device tree summary of the current tree. An entry may
carry "retry_after": it is then used only until that time, for answers worth asking again later (no answer, a quick
verdict after a cut reply, a failure that would repeat). Every read refreshes the file time, and prune() drops what
no run has read for a while.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
from pathlib import Path

PRUNE_DAYS = 60  # default of memo_days in ai.yaml


def key(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(str(p).encode())
        h.update(b"\0")
    return h.hexdigest()


def stable_diff(diff: str) -> str:
    """Only the files and the added and removed lines. Line numbers and context lines change when other patches
    touch the same functions, the change itself does not."""
    keep = [l for l in diff.splitlines()
            if l.startswith("diff --git") or (l[:1] in ("+", "-") and not l.startswith(("+++", "---")))]
    return "\n".join(keep)


def profile_key(profile: str) -> str:
    """The part of a board profile that changes the answer: see track.Profile."""
    return getattr(profile, "key", profile)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def later(days: int) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).isoformat(timespec="seconds")


class Memo:
    def __init__(self, root: Path):
        self.root = root

    def path(self, kind: str, k: str) -> Path:
        return self.root / "memo" / kind / k[:2] / f"{k}.json"

    def get(self, kind: str, k: str, legacy: list[Path] = ()) -> dict | None:
        """The entry, or None when missing or past retry_after. A hit under a legacy path moves to the new key."""
        p = self.path(kind, k)
        src = p if p.exists() else next((q for q in legacy if q.exists()), None)
        if src is None:
            return None
        try:
            data = json.loads(src.read_text())
        except (OSError, ValueError):
            return None
        due = data.get("retry_after") if isinstance(data, dict) else None
        if due and now() >= due:
            return None
        if src != p:
            p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, p)
        os.utime(p)
        return data

    def put(self, kind: str, k: str, data: dict, retry_days: int | None = None) -> None:
        entry = {**data, "retry_after": later(retry_days)} if retry_days else data
        p = self.path(kind, k)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(entry))


def prune(root: Path, days: int = PRUNE_DAYS) -> int:
    """Delete memo entries and legacy cache files no run has read for days. Returns how many went."""
    cut = dt.datetime.now().timestamp() - days * 86400
    gone = 0
    for sub in ("memo", "cache", "assess", "review"):
        d = root / sub
        if not d.is_dir():
            continue
        for f in d.rglob("*.json"):
            if f.stat().st_mtime < cut:
                f.unlink()
                gone += 1
    return gone
