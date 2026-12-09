"""A kernel tree with one target's series as git commits, for people who change patches by hand.

`qlp edit` applies the series on its base the way Armbian does, one commit per patch with the patch's author, date
and message, and marks each commit with its patch file in a git note that follows rebase and amend. Change the
commits there with plain git. `qlp save` writes them back: the commits changed since `qlp edit` are exported in
Armbian's format, new commits become new patch files in the family's own number range, and patches whose commits
are gone are removed. Untouched patches keep their file as it is.
Patch files that hold several patches and the dt/ and overlay/ files are not touched, edit those in the archive.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import git as gitpython

from . import log
from .apply import apply_series, ordered_patch_files
from .bump import _commit_as, keep_dateless
from .gitops import CACHE, fetch_base, worktree
from .importer import load_lock
from .layout import load_family, target_dir

NOTES = "refs/notes/qlp-{family}-{target}"  # worktrees share kernel.git and its refs, so one notes ref per target


def notes(family: str, target: str) -> str:
    return NOTES.format(family=family, target=target)


def _state(family: str, target: str) -> Path:
    return CACHE / "work" / f"edit-{family}-{target}.json"


def _git(work: Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=work, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def _identity(work: Path) -> dict:
    """Committer of the edit tree: the person's own git identity."""
    name = _git(work, "config", "user.name", check=False) or "qlp"
    email = _git(work, "config", "user.email", check=False) or "qlp@localhost"
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}


def _note(work: Path, ref: str, name: str, sha: str) -> None:
    """A git note is a commit on the notes ref, so it needs an identity even where git has none configured."""
    who = _identity(work)
    _git(work, "-c", f"user.name={who['GIT_COMMITTER_NAME']}", "-c", f"user.email={who['GIT_COMMITTER_EMAIL']}",
         "notes", "--ref", ref, "add", "-f", "-m", name, sha)


def edit(family: str, target: str, force: bool = False) -> tuple[Path, list[str]]:
    """The edit tree and the patches that did not apply on the base. An edit tree with commits that save has not
    written yet is kept unless force is set."""
    state, ref = _state(family, target), notes(family, target)
    old = CACHE / "work" / f"edit-{family}-{target}"
    if not force and state.exists() and (old / ".git").exists():
        head = json.loads(state.read_text()).get("head")
        if _git(old, "rev-parse", "HEAD", check=False) != head or _git(old, "status", "--porcelain", "-uno", check=False):
            raise RuntimeError(f"{old} has work that qlp save has not written yet, save it or pass --force to drop it")
    info = load_lock(family)["targets"][target]
    base = fetch_base(info.get("KERNELSOURCE"), info["KERNELBRANCH"])
    work = worktree(f"edit-{family}-{target}", base)
    for key, value in (("notes.rewriteRef", "refs/notes/qlp-*"), ("notes.rewrite.amend", "true"),
                       ("notes.rewrite.rebase", "true")):
        _git(work, "config", key, value)
    _git(work, "update-ref", "-d", ref, check=False)
    identity = _identity(work)
    failed: list[str] = []
    prints: dict[str, str] = {}

    def each(name: str, patch) -> None:
        if {"failed_apply", "missing_file", "invalid_diff"} & set(patch.problems):
            failed.append(name)
            _git(work, "reset", "-q", "--hard")
            _git(work, "clean", "-q", "-fd")
            return
        sha = _commit_as(work, patch, identity)
        _note(work, ref, name, sha)
        prints[name] = _fingerprint(work, sha)

    apply_series(family, target, work, after_each=each)
    state.write_text(json.dumps({"base": base, "kernelbranch": info["KERNELBRANCH"], "head": _git(work, "rev-parse", "HEAD"),
                                 "failed": sorted({f.split(":")[0] for f in failed}), "prints": prints}))
    return work, failed


def _fingerprint(work: Path, sha: str) -> str:
    """Author, message and the change itself without line numbers: equal when a rebase only moved the commit."""
    import hashlib

    meta = _git(work, "show", "-s", "--format=%an%n%ae%n%B", sha)
    diff = subprocess.run(["git", "show", "--format=", sha], cwd=work, capture_output=True, text=True).stdout
    pid = subprocess.run(["git", "patch-id", "--stable"], cwd=work, input=diff, capture_output=True, text=True).stdout.split()
    return hashlib.sha256((meta + "\0" + (pid[0] if pid else "")).encode()).hexdigest()


def _slug(subject: str) -> str:
    """The file name git format-patch gives a subject."""
    return re.sub(r"[^A-Za-z0-9_.]+", "-", subject).strip("-.")[:52].rstrip("-.")


def _next_number(family: str, target: str, taken: set[int]) -> int:
    rng = (load_family(family)["targets"].get(target, {}).get("numbering") or {}).get("mine")
    lo, hi = (rng or [max(taken, default=0) + 1, 9998])
    n = next((n for n in range(lo, hi + 1) if n not in taken), None)
    if n is None:
        raise RuntimeError(f"no free patch number left in {lo}-{hi}")
    return n


def save(family: str, target: str) -> dict[str, list[str]]:
    """Write the edit tree back to the archive. Returns the written, added and removed patch files."""
    from .track import mbox_safe

    state = _state(family, target)
    if not state.exists():
        raise RuntimeError(f"no edit tree for {family}/{target}, run qlp edit first")
    data = json.loads(state.read_text())
    base = data["base"]
    work = CACHE / "work" / f"edit-{family}-{target}"
    archive = target_dir(family, target) / "archive"
    files = [pf.file_name for pf in ordered_patch_files(archive)]
    multi = {pf.file_name for pf in ordered_patch_files(archive) if pf.multiple_patches_in_file}
    taken = {int(m.group(1)) for f in files if (m := re.match(r"(\d{4})-", f))}
    repo = gitpython.Repo(work)
    out: dict[str, list[str]] = {"written": [], "added": [], "removed": []}
    kept: set[str] = set(data.get("failed", []))  # patches that did not apply have no commit, they stay as they are
    order: list[str] = []
    for sha in _git(work, "rev-list", "--reverse", f"{base}..HEAD").split():
        note = _git(work, "notes", "--ref", notes(family, target), "show", sha, check=False)
        name = note.split(":")[0] if note else ""
        same = bool(note) and data.get("prints", {}).get(note) == _fingerprint(work, sha)
        if name in multi:
            kept.add(name)
            if not same:
                log.warn(f"{name} holds several patches, edit it in the archive, the tree change is not saved")
            continue
        if same and (archive / name).exists():
            kept.add(name)  # unchanged since qlp edit: the file stays as it is, offsets and all
            order.append(name)
            continue
        text = mbox_safe(_export(repo, sha))
        if not name:
            n = _next_number(family, target, taken)
            taken.add(n)
            name = f"{n:04d}-{_slug(repo.commit(sha).summary)}.patch"
            _note(work, notes(family, target), name, sha)
            out["added"].append(name)
        kept.add(name)
        order.append(name)
        path = archive / name
        if path.exists():  # a patch that had no Date header keeps having none
            head = path.read_text(errors="replace").split("\n\n", 1)[0]
            text = keep_dateless(text, "\nDate: " in "\n" + head)
        if not path.exists() or path.read_text() != text:
            path.write_text(text)
            if name not in out["added"]:
                out["written"].append(name)
    for name in files:
        if name not in kept and name not in multi:
            (archive / name).unlink()
            out["removed"].append(name)
    state.write_text(json.dumps({**data, "head": _git(work, "rev-parse", "HEAD")}))
    if order != sorted(order):  # Armbian applies by file name, a new patch placed mid-series would move to the end
        log.warn("the file names no longer follow the commit order, rename the new patches so they sort where they belong: "
                 + ", ".join(n for i, n in enumerate(order) if i and n < order[i - 1]))
    return out


def _export(repo, sha: str) -> str:
    from .bump import export_commit_as_patch

    return export_commit_as_patch(repo, sha)
