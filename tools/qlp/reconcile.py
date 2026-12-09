"""Bring changes made directly in armbian/build into the repo, without undoing ours.

Three versions of every mirrored file: base is armbian/build at the commit of the last import (armbian_sha in
armbian.lock.yaml), ours is the repo, theirs is armbian/build now. Only files Armbian changed since base are
looked at. If ours still equals base, theirs is taken. If ours already equals theirs, nothing to do. If both
changed, a text merge is tried and a conflict keeps ours and is listed for a human. The lock moves to the new
commit only when nothing conflicts, so an unresolved change is offered again on the next run.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import log
from .armbian import ArmbianRepo
from .importer import LOCK_NAME, _repo_files, _write, load_lock, resolve_lock
from .layout import FAMILIES_DIR, REPO_ROOT, mirrors_for
from .pr import SOB, _ensure, _from_main, _gh, _git, _push, _snapshot, _staged


@dataclass
class Change:
    path: str          # repo path
    armbian: str       # armbian path now
    action: str        # take | delete | merge | conflict
    data: bytes | None = None
    executable: bool = False


@dataclass
class FamilyResult:
    family: str
    base: str
    head: str
    changes: list[Change] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)      # KERNELBRANCH and friends that moved
    commits: list[str] = field(default_factory=list)    # armbian/build commits behind the changes
    new_lock: dict = field(default_factory=dict)

    @property
    def conflicts(self) -> list[Change]:
        return [c for c in self.changes if c.action == "conflict"]


def _ids(repo: ArmbianRepo, prefix: str, is_dir: bool) -> dict[str, tuple[str, str]]:
    """rel path -> (mode, blob id) without fetching blob contents."""
    target = prefix.rstrip("/") + ("/" if is_dir else "")
    out = repo._git("ls-tree", "-r", "-z", repo.sha, "--", target)
    ids = {}
    for entry in out.split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, _, oid = meta.split()
        ids[path[len(target):] if is_dir else ""] = (mode, oid)
    return ids


def _blob_id(path: Path) -> str:
    return subprocess.run(["git", "hash-object", "--no-filters", str(path)], capture_output=True, text=True, check=True).stdout.strip()


def _merge(ours: bytes, base: bytes, theirs: bytes) -> bytes | None:
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
            f = Path(tmp) / name
            f.write_bytes(data)
            files.append(str(f))
        r = subprocess.run(["git", "merge-file", "-p", *files], capture_output=True)
    return r.stdout if r.returncode == 0 else None


def family(armbian: Path, ref: str, fam: str) -> FamilyResult | None:
    lock = load_lock(fam, raw=True)
    base = ArmbianRepo(armbian, lock["armbian_sha"])
    head = ArmbianRepo(armbian, ref)
    if base.sha == head.sha:
        return None
    new_lock = resolve_lock(head, fam)
    res = FamilyResult(fam, base.sha, head.sha, new_lock=new_lock)
    for target, old in lock["targets"].items():
        new = new_lock["targets"].get(target, {})
        for k in sorted(set(old) | set(new)):
            if old.get(k) != new.get(k):
                res.facts.append(f"{target}: {k} {old.get(k, '-')} -> {new.get(k, '-')}")
    if lock.get("uboot") != new_lock.get("uboot"):
        res.facts.append(f"u-boot: {lock.get('uboot')} -> {new_lock.get('uboot')}")
    old_m = {str(m.repo): m for m in mirrors_for(fam, lock)}
    paths = []
    for m in mirrors_for(fam, new_lock):
        was = old_m.get(str(m.repo), m)
        paths += [was.armbian, m.armbian]
        b_ids, h_ids = _ids(base, was.armbian, m.is_dir), _ids(head, m.armbian, m.is_dir)
        ours = _repo_files(m)
        for rel in sorted(set(b_ids) | set(h_ids)):
            if b_ids.get(rel) == h_ids.get(rel):
                continue  # Armbian did not touch it
            repo_path = (m.repo / rel) if m.is_dir else m.repo
            arm = f"{m.armbian}/{rel}" if m.is_dir else m.armbian
            o = ours.get(rel)
            o_id = _blob_id(o) if o else None
            b_id = b_ids[rel][1] if rel in b_ids else None
            h_id = h_ids[rel][1] if rel in h_ids else None
            if o_id == h_id:
                continue  # we already have their version
            rp = str(repo_path.relative_to(REPO_ROOT))
            if o_id == b_id:  # untouched here since the import: take theirs
                if h_id is None:
                    res.changes.append(Change(rp, arm, "delete"))
                else:
                    res.changes.append(Change(rp, arm, "take", head.show(arm), h_ids[rel][0] == "100755"))
                continue
            if o is None or b_id is None or h_id is None:  # added or removed on one side, changed on the other
                res.changes.append(Change(rp, arm, "conflict"))
                continue
            was_arm = f"{was.armbian}/{rel}" if m.is_dir else was.armbian
            merged = _merge(o.read_bytes(), base.show(was_arm), head.show(arm))
            if merged is None:
                res.changes.append(Change(rp, arm, "conflict"))
            else:
                res.changes.append(Change(rp, arm, "merge", merged, h_ids[rel][0] == "100755"))
    conf = lock.get("family_conf")
    log_paths = sorted(set(paths + ([conf] if conf else [])))
    out = head._git("log", "--format=%h%x09%an%x09%s", f"{base.sha}..{head.sha}", "--", *log_paths)
    res.commits = [l for l in out.splitlines() if l][:50]
    return res


def apply(res: FamilyResult) -> list[Path]:
    """Write the result into the repo. Returns the files touched, deleted ones included."""
    touched = []
    for c in res.changes:
        p = REPO_ROOT / c.path
        if c.action == "delete":
            if p.exists():
                p.unlink()
            touched.append(p)
        elif c.action in ("take", "merge"):
            _write(p, c.data, c.executable)
            touched.append(p)
    if not res.conflicts:
        lock_file = FAMILIES_DIR / res.family / LOCK_NAME
        with open(lock_file, "w") as f:
            f.write("# Generated by `qlp import`. Do not edit.\n")
            yaml.safe_dump(res.new_lock, f, sort_keys=False)
        touched.append(lock_file)
    return touched


def body(results: list[FamilyResult]) -> str:
    out = ["Changes made directly in armbian/build since the last import. Files we did not touch here are taken as they are, "
           "files both sides changed are merged, and the ones that conflict keep our copy and are listed below.", ""]
    for r in results:
        n = {a: sum(1 for c in r.changes if c.action == a) for a in ("take", "delete", "merge", "conflict")}
        out += [f"### {r.family}", "", f"armbian/build `{r.base[:12]}..{r.head[:12]}`: {n['take']} taken, {n['delete']} removed, "
                f"{n['merge']} merged, {n['conflict']} in conflict.", ""]
        if r.facts:
            out += ["Branch settings that moved:", ""] + [f"- `{f}`" for f in r.facts] + [""]
        if r.conflicts:
            out += ["Conflicts, our copy kept, please merge by hand:", ""] + [f"- `{c.armbian}`" for c in r.conflicts] + [""]
        if r.commits:
            out += ["<details><summary>armbian/build commits</summary>", "", "| Commit | Author | Subject |", "|:--|:--|:--|"]
            for line in r.commits:
                sha, author, subject = (line.split("\t") + ["", ""])[:3]
                subject = subject.replace("|", "\\|").replace("@", "&#64;").replace("<", "&lt;")
                out.append(f"| [`{sha}`](https://github.com/armbian/build/commit/{sha}) | {author.replace('@', '&#64;')} | {subject} |")
            out += ["", "</details>", ""]
    return "\n".join(out)


def open_pr(results: list[FamilyResult], push_url: str) -> str:
    """One rolling PR for every family, branch bot/armbian-import."""
    branch = "bot/armbian-import"
    found = json.loads(_gh("pr", "list", "--head", branch, "--state", "open", "--json", "number,labels") or "[]")
    existing = str(found[0]["number"]) if found else ""
    changed = [r for r in results if r.changes or r.facts]
    if not changed:
        if existing:
            _gh("pr", "close", existing, "--delete-branch", "--comment", "armbian/build and this repo agree again.")
        log.ok("armbian/build has nothing new for us")
        return ""
    touched = [p for r in changed for p in apply(r)]
    keep = [p for p in touched if p.exists()]
    gone = [p for p in touched if not p.exists()]
    saved = _snapshot(keep)
    _git("fetch", "-q", push_url, "+refs/heads/main:refs/remotes/origin/main")
    _from_main(branch, push_url, saved)
    for p in gone:
        if p.exists():
            p.unlink()
    for r in changed:
        files = [str(Path(c.path)) for c in r.changes if c.action != "conflict"]
        lock_file = str((FAMILIES_DIR / r.family / LOCK_NAME).relative_to(REPO_ROOT))
        _git("add", "-A", "--", *(files + [lock_file]))
        if _staged():
            _git("commit", "-q", "-m", f"families/{r.family}: import the changes made in armbian/build",
                 "-m", f"armbian/build {r.base[:12]}..{r.head[:12]}.", "--trailer", SOB)
    if not _staged() and subprocess.run(["git", "diff", "--quiet", "refs/remotes/origin/main", "HEAD"], cwd=REPO_ROOT).returncode == 0:
        log.ok("nothing to commit after the merge")
        return existing or ""
    if not _push(branch, push_url, found[0] if found else None):
        log.ok(f"#{existing} already carries this import")
    text = body(changed)
    body_file = REPO_ROOT / ".cache" / "armbian-import.md"
    body_file.parent.mkdir(parents=True, exist_ok=True)
    body_file.write_text(text)
    labels = ["bot", "armbian-import"] + (["needs-human"] if any(r.conflicts for r in changed) else [])
    labels += [f"family: {r.family}" for r in changed]
    _ensure(labels)
    title = "Import changes made in armbian/build" + (f" ({', '.join(r.family for r in changed)})")
    if existing:
        have = {l["name"] for l in found[0].get("labels", [])}
        stale = [l for l in have if (l == "needs-human" or l.startswith("family: ")) and l not in labels]
        _gh("pr", "edit", existing, "--title", title, "--body-file", str(body_file), *sum((["--add-label", l] for l in labels), []),
            *sum((["--remove-label", l] for l in stale), []))
        return existing
    return _gh("pr", "create", "--head", branch, "--base", "main", "--title", title, "--body-file", str(body_file),
               *sum((["--label", l] for l in labels), []))
