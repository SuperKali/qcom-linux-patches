"""Base bumps: apply the series on the newest release of the same stable series and prepare the move.

check() tells what moving would take. prepare() does it for a pull request, either a bump of a pinned tag or a
refresh of a target that follows the floating stable branch (linux-X.Y.y) once a release breaks a patch: patches the release already carries
are dropped, patches that apply with fuzz are refreshed on the new base, and the ones that fail are merged with git
and, when that conflicts, handed to the AI (task T3) behind the usual guards. What still fails is listed for a
human. Armbian owns KERNELBRANCH: a bump records the new tag in families/<family>/base.yaml, and the maintainer
sets it in the Armbian family conf when exporting. A refresh changes only patches.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import git as gitpython

from . import log, watch
from .apply import apply_series
from .gitops import fetch_base, worktree
from .layout import REPO_ROOT, target_dir

sys.path.insert(0, str(Path(__file__).parent / "vendor_armbian"))
from common.patching_utils import export_commit_as_patch  # noqa: E402


@dataclass
class BumpCheck:
    to: str
    applied: int = 0
    total: int = 0
    drop: list[str] = field(default_factory=list)     # already in the new base
    rebase: list[str] = field(default_factory=list)   # does not apply any more
    fuzz: int = 0

    def summary(self) -> str:
        parts = [f"on {self.to} {self.applied - self.fuzz} of {self.total} patches apply cleanly"]
        if self.fuzz:
            parts.append(f"{self.fuzz} with fuzz")
        if self.drop:
            parts.append(f"{len(self.drop)} already in {self.to} and can be dropped: {', '.join(self.drop)}")
        if self.rebase:
            parts.append(f"{len(self.rebase)} need a rebase: {', '.join(self.rebase)}")
        return ", ".join(parts)


def classify(work: Path, archive: Path, failed: list[str]) -> tuple[list[str], list[str]]:
    """Split failed patches into already applied (a reverse dry run succeeds) and needing a rebase."""
    drop, rebase = [], []
    for name in failed:
        file = name.split(":")[0]
        r = subprocess.run(["patch", "-p1", "-R", "--dry-run", "--batch", "-f", "-i", str(archive / file)],
                           cwd=work, capture_output=True, text=True)
        (drop if r.returncode == 0 and ":" not in name else rebase).append(file)
    return drop, rebase


FLOATING = re.compile(r"^branch:linux-\d+\.\d+\.y$")


def floating(kernelbranch: str, source: str | None) -> bool:
    """The target follows the stable branch of its series, the Armbian default when KERNELBRANCH is unset."""
    return not source and bool(FLOATING.match(kernelbranch))


def version_of(work: Path) -> str:
    """Release of a kernel tree, from its Makefile: v7.3.9."""
    head = (work / "Makefile").read_text(errors="replace")[:600]
    v = {k: re.search(rf"^{k} = (\d+)", head, re.M) for k in ("VERSION", "PATCHLEVEL", "SUBLEVEL")}
    return "v" + ".".join(m.group(1) for m in v.values() if m)


def last_good(family: str, target: str, below: str, tags: list[str] | None = None, tries: int = 8) -> str | None:
    """Newest release before `below` where the whole series applies, the base a refresh starts from."""
    key = watch._key(below)
    tags = tags if tags is not None else watch._tags(watch.STABLE, f"v{key[0]}.{key[1]}.*")
    older = sorted((t for t in tags if len(watch._key(t)) == 3 and watch._key(t)[:2] == key[:2] and watch._key(t) < key),
                   key=watch._key, reverse=True)
    for tag in older[:tries]:
        if not apply_series(family, target, worktree(f"good-{family}-{target}", fetch_base(None, f"tag:{tag}"))).failed:
            return tag
    return None


def newest(kernelbranch: str, tags: list[str] | None = None) -> str | None:
    """Newest release of the same stable series, None when the base is not a stable tag or is already the newest."""
    ours = watch.base_version(kernelbranch)
    if not kernelbranch.startswith("tag:") or len(ours) != 3:
        return None
    tags = tags if tags is not None else watch._tags(watch.STABLE, f"v{ours[0]}.{ours[1]}.*")
    newer = sorted((t for t in tags if watch._key(t)[:2] == ours[:2] and len(watch._key(t)) == 3 and watch._key(t) > ours),
                   key=watch._key)
    return newer[-1] if newer else None


def check(family: str, target: str, kernelbranch: str, tags: list[str] | None = None) -> BumpCheck | None:
    """None when the base is not a stable tag or is already the newest one."""
    to = newest(kernelbranch, tags)
    if not to:
        return None
    archive = target_dir(family, target) / "archive"
    sha = fetch_base(None, f"tag:{to}")
    wt = worktree(f"bump-{family}-{target}", sha)
    res = apply_series(family, target, wt, archive)
    out = BumpCheck(to=to, applied=res.applied, total=res.total,
                    fuzz=sum(1 for t in res.problems.values() if "needs_rebase" in t))
    out.drop, out.rebase = classify(wt, archive, res.failed)
    log.info(f"bump check: {out.summary()}")
    return out


@dataclass
class BumpPlan:
    to: str                                                     # release the series is rebuilt for
    base: str                                                   # ref the old series applies on
    kind: str = "bump"                                          # bump (pinned tag) | refresh (floating branch)
    ref: str = ""                                               # KERNELBRANCH the target follows
    total: int = 0
    drop: list[str] = field(default_factory=list)              # the release carries them
    refresh: dict[str, str] = field(default_factory=dict)      # file -> text regenerated on the new base
    resolved: dict[str, dict] = field(default_factory=dict)    # file -> {text, how, notes, confidence}
    manual: dict[str, str] = field(default_factory=dict)       # file -> why it still needs a human

    def summary(self) -> str:
        verb = "moving to" if self.kind == "bump" else "refreshing for"
        parts = [f"{verb} {self.to}: {len(self.drop)} to drop, {len(self.refresh)} refreshed, {len(self.resolved)} rebased"]
        if self.manual:
            parts.append(f"{len(self.manual)} still by hand: {', '.join(self.manual)}")
        return ", ".join(parts)


def _git(work: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=work, capture_output=True, text=True, env=env)


def _commit_as(work: Path, patch, identity: dict) -> str:
    """Commit the work tree with the patch's author, date and message, as Armbian's rewrite does."""
    env = {**os.environ, **identity, "GIT_AUTHOR_NAME": patch.from_name or identity["GIT_AUTHOR_NAME"],
           "GIT_AUTHOR_EMAIL": patch.from_email or identity["GIT_AUTHOR_EMAIL"]}
    if patch.date:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = patch.date.isoformat()
    _git(work, "clean", "-q", "-f", "--", "*.orig", "*.rej")  # GNU patch leaves these when it applies with fuzz
    _git(work, "add", "-A")
    msg = f"{patch.subject}\n\n{patch.desc or ''}".rstrip() + "\n"
    r = subprocess.run(["git", "commit", "-q", "--no-verify", "--allow-empty", "-F", "-"], cwd=work, input=msg,
                       capture_output=True, text=True, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"commit failed: {r.stderr.strip()[:200]}")
    return _git(work, "rev-parse", "HEAD").stdout.strip()


def _clean(work: Path) -> None:
    _git(work, "cherry-pick", "--abort")
    _git(work, "reset", "-q", "--hard", "HEAD")
    _git(work, "clean", "-q", "-fd")


BUMP_REF, MAIN_REF = "refs/qlp/bump", "refs/qlp/main"


def fetch_open(family: str, target: str) -> bool:
    """The branch of the open bump pull request and main, when there is one, for from_branch()."""
    r = subprocess.run(["git", "fetch", "-q", "--depth=50", "origin", f"+refs/heads/bot/{family}-{target}/bump:{BUMP_REF}",
                        f"+refs/heads/main:{MAIN_REF}"], cwd=REPO_ROOT, capture_output=True, text=True)
    return r.returncode == 0


def _out(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True)


def from_branch(family: str, target: str, ref: str = BUMP_REF, main: str = MAIN_REF) -> tuple[dict[str, dict], set[str]]:
    """What the open bump pull request already did: patches it changed and patches it dropped. A patch main touched
    since the branch was built is left out, main wins. Reusing them keeps the branch stable from one run to the next,
    saves AI calls, and keeps a fix someone pushed by hand: "by" is its author when that is not the bot."""
    base = _out("merge-base", main, ref).stdout.strip()
    if not base:
        return {}, set()
    rel = str((target_dir(family, target) / "archive").relative_to(REPO_ROOT))
    kept, gone = {}, set()
    for line in _out("diff", "--name-status", base, ref, "--", rel).stdout.splitlines():
        status, _, path = line.partition("\t")
        if not path.endswith(".patch") or _out("show", f"{base}:{path}").stdout != _out("show", f"HEAD:{path}").stdout:
            continue
        if status == "D":
            gone.add(Path(path).name)
        elif status == "M":
            who = _out("log", "-1", "--format=%an <%ae>", f"{base}..{ref}", "--", path).stdout.strip()
            kept[Path(path).name] = {"text": _out("show", f"{ref}:{path}").stdout, "by": "" if "[bot]" in who else who}
    return kept, gone


def prepare(family: str, target: str, base: str, to_ref: str, to: str, kind: str, old_series: dict[str, str], identity: dict,
            resolve=None, safe=lambda t: t, kept: dict[str, dict] | None = None, gone: set[str] | None = None) -> BumpPlan:
    """Rebuild the series on to_ref (release `to`). old_series maps a patch name to its commit on base.

    resolve(name, patch_text, files, old_base, new_base) returns (status, merged files, notes, confidence) or None
    when the AI is not there. safe() is applied to every exported text (mbox escaping). kept and gone come from from_branch()."""
    archive = target_dir(family, target) / "archive"
    plan = BumpPlan(to=to, base=base, kind=kind, ref=to_ref)
    wt = worktree(f"bump-{family}-{target}", fetch_base(None, to_ref))
    kernelbranch = base
    repo = gitpython.Repo(wt)
    env = {**os.environ, **identity}

    def each(name: str, patch) -> None:
        plan.total += 1
        file, multi = name.split(":")[0], ":" in name
        failed = "failed_apply" in patch.problems or "invalid_diff" in patch.problems
        if not failed:
            commit = _commit_as(wt, patch, identity)
            if "needs_rebase" in patch.problems and not multi:
                plan.refresh[file] = safe(export_commit_as_patch(repo, commit))
            return
        _clean(wt)
        if multi:
            plan.manual[file] = "holds several patches, rebase it by hand"
            return
        rev = _git(wt, "apply", "--check", "-R", "-p1", str(archive / file))
        rp = subprocess.run(["patch", "-p1", "-R", "--dry-run", "--batch", "-f", "-i", str(archive / file)], cwd=wt,
                            capture_output=True, text=True)
        if rev.returncode == 0 or rp.returncode == 0:
            plan.drop.append(file)
            return
        if file in (gone or set()):  # the pull request dropped it already, the AI said the release carries it
            plan.drop.append(file)
            return
        prev = (kept or {}).get(file)
        if prev:
            fixed = subprocess.run(["patch", "-p1", "-N", "--batch", "-s"], cwd=wt, input=prev["text"], capture_output=True,
                                   text=True)
            if fixed.returncode == 0:
                _commit_as(wt, patch, identity)
                plan.resolved[file] = {"text": prev["text"], "how": "by hand" if prev["by"] else "previous run",
                                       "by": prev["by"], "notes": [], "confidence": "-"}
                return
            _clean(wt)
        old = old_series.get(name)
        if not old:
            plan.manual[file] = "does not apply and its old commit is unknown"
            return
        pick = subprocess.run(["git", "-c", "merge.conflictStyle=zdiff3", "cherry-pick", "--no-commit", old], cwd=wt,
                              capture_output=True, text=True, env=env)
        if pick.returncode == 0:  # git's 3-way merge settles what GNU patch could not
            plan.resolved[file] = {"text": safe(export_commit_as_patch(repo, _commit_as(wt, patch, identity))),
                                   "how": "git merge", "notes": [], "confidence": "high"}
            return
        status = _git(wt, "status", "--porcelain").stdout
        conflicted = [l[3:] for l in status.splitlines() if l[:2] in ("UU", "AA", "DU", "UD", "AU", "UA")]
        files = {p: (wt / p).read_text(errors="replace") for p in conflicted if (wt / p).is_file()}
        answer = resolve(name, (archive / file).read_text(errors="replace"), files, kernelbranch, to_ref) \
            if resolve and files and len(files) == len(conflicted) else None
        if answer and answer[0] == "obsolete":
            _clean(wt)
            plan.drop.append(file)
            return
        if answer and answer[0] == "resolved":
            for p, text in answer[1].items():
                (wt / p).write_text(text)
            plan.resolved[file] = {"text": safe(export_commit_as_patch(repo, _commit_as(wt, patch, identity))),
                                   "how": "AI", "notes": answer[2], "confidence": answer[3]}
            return
        why = f"conflicts in {', '.join(conflicted) or 'unknown files'}"
        if answer and answer[0] == "deferred":
            why += ", the AI budget ran out and the next run tries again"
        elif answer:
            why += f", the AI answered {answer[0]}"
        plan.manual[file] = why
        _clean(wt)

    apply_series(family, target, wt, archive, after_each=each)
    log.info(f"bump: {plan.summary()}")
    return plan
