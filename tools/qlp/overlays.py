"""Overlay folders (radxa-overlays): keep archive/overlay in step with the upstream .dtso files.

Overlays are plain files that Armbian copies into the tree, so they are synced as files, not patches. Each
upstream file is merged 3-way: base is the upstream version our copy came from (recorded in
sources.lock.yaml, or found once in the upstream history), ours is archive/overlay, theirs is upstream now.

  new upstream file             add it
  ours == base                  take theirs
  theirs == base                ours is a local change, keep it
  both changed                  git merge-file, a conflict is listed for a human
  removed upstream              listed, never deleted by the bot

Every added or changed overlay is compiled and applied to the board dtb with fdtoverlay before it is proposed.
"""

from __future__ import annotations

import fnmatch
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import build, log
from .filetree import load_lock, merge
from .gitops import git
from .layout import REPO_ROOT, target_dir
from .patchdir import CACHE


@dataclass
class OverlayChange:
    name: str
    path: str          # repo path of the overlay file
    action: str        # add | update | merge | conflict | removed
    reason: str
    url: str
    theirs: str        # upstream commit of the file now
    data: str = ""


def _clone(repo: str, ref: str, name: str) -> Path:
    """Full clone, overlay repos are small and the history gives the base of each file."""
    dest = CACHE / name
    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "-q", "--no-checkout", "-b", ref, repo, str(dest))
    else:
        git("fetch", "-q", "origin", f"+{ref}:refs/remotes/origin/{ref}", cwd=dest)
        git("update-ref", f"refs/heads/{ref}", f"refs/remotes/origin/{ref}", cwd=dest)
    return dest


def _show(clone: Path, commit: str, path: str) -> str | None:
    r = subprocess.run(["git", "show", f"{commit}:{path}"], cwd=clone, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def _history(clone: Path, ref: str, path: str) -> list[str]:
    return git("log", "--format=%H", ref, "--", path, cwd=clone).splitlines()


def _closest(clone: Path, ref: str, path: str, ours: str) -> str | None:
    """The upstream commit whose version of path is closest to ours, where our copy most likely started."""
    import difflib

    best = None
    for commit in _history(clone, ref, path)[:40]:
        text = _show(clone, commit, path)
        if text is None:
            continue
        n = sum(1 for l in difflib.unified_diff(text.splitlines(), ours.splitlines(), lineterm="", n=0)
                if l[:1] in "+-" and not l.startswith(("+++", "---")))
        if best is None or n < best[0]:
            best = (n, commit)
        if n == 0:
            break
    return best[1] if best else None


def sync(source: dict, family: str, target: str) -> tuple[list[OverlayChange], dict[str, str]]:
    """Changes to propose and lock entries (file -> upstream commit) for files already in step."""
    ref = source.get("ref", "main")
    clone = _clone(source["repo"], ref, f"{family}-{source['id']}")
    key = f"{source['id']}/{target}"
    lock = load_lock(family).get(key, {})
    ours_dir = target_dir(family, target) / "archive" / "overlay"
    web = source["repo"].removesuffix(".git")
    listed = git("ls-tree", "--name-only", ref, f"{source['path']}/", cwd=clone).splitlines()
    names = sorted(Path(p).name for p in listed
                   if any(fnmatch.fnmatch(Path(p).name, i) for i in source.get("include", ["*.dtso"]))
                   and not any(fnmatch.fnmatch(Path(p).name, x) for x in source.get("exclude", [])))
    changes, records = [], {}
    for name in names:
        up = f"{source['path']}/{name}"
        now = (_history(clone, ref, up) or [""])[0]
        theirs = _show(clone, ref, up) or ""
        url = f"{web}/blob/{now}/{up}"
        mine = ours_dir / name
        rel = str(mine.relative_to(REPO_ROOT))
        if not mine.exists():
            if lock.get(name) == "dropped":  # removed here on purpose
                continue
            changes.append(OverlayChange(name, rel, "add", f"new in {source['id']}", url, now, theirs))
            continue
        ours = mine.read_text(errors="replace")
        if ours == theirs:
            records[name] = now
            continue
        base_commit = lock.get(name) or _closest(clone, ref, up, ours)
        base = _show(clone, base_commit, up) if base_commit else None
        if base is None:
            changes.append(OverlayChange(name, rel, "conflict", f"differs from {source['id']} and no upstream version is "
                                                               "close to ours, compare by hand", url, now))
            continue
        if theirs == base:
            records[name] = base_commit  # a local change on top of that version, nothing new upstream
            continue
        if ours == base:
            changes.append(OverlayChange(name, rel, "update", f"{source['id']} changed it since {base_commit[:10]}", url, now, theirs))
            continue
        merged, conflicts = merge(ours, base, theirs)
        if conflicts:
            changes.append(OverlayChange(name, rel, "conflict", f"{source['id']} changed it since {base_commit[:10]} and "
                                                               f"{conflicts} block(s) clash with our changes", url, now))
        else:
            changes.append(OverlayChange(name, rel, "merge", f"{source['id']} changes since {base_commit[:10]} merged with ours",
                                         url, now, merged))
    for p in sorted(ours_dir.glob("*.dtso")):
        if p.name not in names and any(fnmatch.fnmatch(p.name, i) for i in source.get("include", ["*.dtso"])) \
                and lock.get(p.name) and lock[p.name] != "dropped":
            changes.append(OverlayChange(p.name, str(p.relative_to(REPO_ROOT)), "removed",
                                         f"no longer in {source['id']}, kept here, delete it by hand if it is obsolete", "", ""))
    n, m = sum(1 for c in changes if c.data), sum(1 for c in changes if c.action in ("conflict", "removed"))
    log.ok(f"{source['id']}: {n} {'overlay' if n == 1 else 'overlays'} to propose, {m} to look at by hand")
    return changes, records


def check(work: Path, dtbs: list[str], overlay_target: str, changes: list[OverlayChange]) -> dict[str, str]:
    """Compile each proposed overlay in the tree and apply it to every board dtb. Returns name -> error."""
    errors: dict[str, str] = {}
    todo = [c for c in changes if c.data]
    if not todo:
        return errors
    out_dir = work / overlay_target
    out_dir.mkdir(parents=True, exist_ok=True)
    for c in todo:
        (out_dir / c.name).write_text(c.data)
    rel = overlay_target.removeprefix("arch/arm64/boot/dts/")
    targets = list(dtbs) + [f"{rel}/{c.name.replace('.dtso', '.dtbo')}" for c in todo]
    failed = build.build(work, targets)
    if any(t in failed for t in ("olddefconfig", "prepare", *dtbs)):
        for c in todo:
            errors[c.name] = f"the board dtb did not build: {', '.join(failed)}"
        return errors
    fdtoverlay = work / "scripts/dtc/fdtoverlay"
    for c in todo:
        if not fdtoverlay.exists():  # built with the dtbs on most configs, the compile check above still ran
            break
        dtbo = f"{rel}/{c.name.replace('.dtso', '.dtbo')}"
        if dtbo in failed:
            errors[c.name] = failed[dtbo][-300:]
            continue
        for dtb in dtbs:
            r = subprocess.run(build.untrusted_cmd(str(fdtoverlay), "-i", str(work / "arch/arm64/boot/dts" / dtb), "-o", "/dev/null",
                                                   str(work / "arch/arm64/boot/dts" / dtbo)),
                               env=build.clean_env(), capture_output=True, text=True)
            if r.returncode != 0:
                errors[c.name] = f"does not apply to {dtb}: {(r.stderr or r.stdout).strip()[-300:]}"
                break
    return errors
