"""Mainline commits whose Fixes: tag points at a patch we carry.

A treeless, shallow clone of torvalds/linux since our mainline release holds only commit messages (about
15 MB), enough to read every Fixes: line. A tag matches one of our patches by its subject or by the commit
we cherry-picked. The matching fixes are fetched in full and proposed first, without the AI assessment:
a fix for code we ship is relevant by definition. They still go through cherry-pick, build and review.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from . import log
from .apply import ordered_patch_files
from .gitops import CACHE, KERNEL_GIT, git
from .layout import target_dir

MAINLINE = "https://github.com/torvalds/linux"
CLONE = CACHE / "mainline.git"
FIXES = re.compile(r"^Fixes:\s*([0-9a-f]{8,40})\s*\(\"(.+?)\"\)\s*$", re.M)
SUBJECT = re.compile(r"^Subject: (.+(?:\n[ \t]+\S.*)*)", re.M)
CHERRY = re.compile(r"\(cherry picked from commit ([0-9a-f]{12,40})\)")
MAX_PER_RUN = 15


def _sync(since: str) -> None:
    if not (CLONE / "HEAD").exists():
        CLONE.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "-q", "--bare", "--filter=tree:0", f"--shallow-exclude={since}", "--single-branch", "--branch", "master",
            MAINLINE, str(CLONE))
    else:
        git("fetch", "-q", "--filter=tree:0", "origin", "+refs/heads/master:refs/heads/master", cwd=CLONE)


def our_patches(family: str, target: str, norm) -> tuple[dict[str, str], dict[str, str]]:
    """normalized subject -> patch file, cherry-picked sha (12) -> patch file."""
    subjects, shas = {}, {}
    for pf in ordered_patch_files(target_dir(family, target) / "archive"):
        text = Path(pf.full_file_path()).read_text(errors="replace")
        for m in SUBJECT.finditer(text):
            subjects[norm(re.sub(r"\s*\n[ \t]+", " ", m.group(1)))] = pf.file_name
        for s in CHERRY.findall(text):
            shas[s[:12]] = pf.file_name
    return subjects, shas


def find(family: str, target: str, mainline_release: str, norm, known_subjects: set[str]) -> list[tuple[str, str, str]]:
    """(full sha, subject, our patch it fixes) for every mainline fix of one of our patches, oldest first."""
    _sync(mainline_release)
    subjects, shas = our_patches(family, target, norm)
    out = git("log", "--reverse", "--format=%H%x1f%s%x1f%B%x1e", "--grep=^Fixes:", "master", cwd=CLONE)
    found = []
    for rec in out.split("\x1e"):
        if not rec.strip():
            continue
        sha, subject, body = rec.strip("\n").split("\x1f", 2)
        if norm(subject) in subjects or norm(subject) in known_subjects:
            continue  # we carry the fix itself already
        for fsha, fsubject in FIXES.findall(body):
            target_patch = shas.get(fsha[:12])
            if not target_patch:
                by_subject = subjects.get(norm(fsubject))
                cited = {s for s, f in shas.items() if f == by_subject}
                if by_subject and not cited:  # a patch that names its upstream commit is matched by that commit only,
                    target_patch = by_subject  # a fix of an earlier version with the same subject is not about ours
            if target_patch:
                found.append((sha, subject, target_patch))
                break
    return found[:MAX_PER_RUN]


def fetch(sha: str) -> bool:
    """The fix with its parent, so it can be cherry-picked from the kernel cache."""
    r = subprocess.run(["git", "-C", str(KERNEL_GIT), "fetch", "-q", "--depth=2", "--no-tags", MAINLINE, sha],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        log.warn(f"could not fetch mainline {sha[:12]}: {r.stderr.strip()[:200]}")
    return r.returncode == 0


def landed(family: str, target: str, norm) -> list[str]:
    """Our patches whose subject is a mainline commit after our release: they go away with the next major."""
    subjects, _ = our_patches(family, target, norm)
    mainline = {norm(s) for s in git("log", "--format=%s", "master", cwd=CLONE).splitlines()}
    return sorted({f for s, f in subjects.items() if s in mainline})
