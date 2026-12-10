"""Track a vendor branch and backport what our series is missing.

Stateless by design: every run starts from main, so the pull requests are rebuilt from scratch
and only changes when the result changes. Patches the maintainer does not want go in decisions/<family>.yaml.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

import git as gitpython
from rich.markup import escape
import yaml

from . import ailog, build, evidence, log, relevance
from .ai.config import load_config as ai_config
from .assess import assess
from .release import removed_uses
from .review import review
from .apply import apply_series, bare_files, ordered_patch_files
from . import bump, commands, compare, describe, fixes, filetree, groups, kconfig, overlays, patchdir, watch
from .gitops import KERNEL_GIT, ensure_cache, fetch_base, git, ls_remote, worktree
from .importer import load_lock
from .layout import REPO_ROOT, load_family, target_dir
from .model import CONFLICTS, SCHEMA, Status

sys.path.insert(0, str(Path(__file__).parent / "vendor_armbian"))
from common.patching_utils import export_commit_as_patch  # noqa: E402

MAX_PER_RUN = 40
RELEASE_LINES = 600  # release diff shown next to a bumped patch in its review
IDENTITY = {"GIT_AUTHOR_NAME": "SuperKali", "GIT_AUTHOR_EMAIL": "hello@superkali.me",
            "GIT_COMMITTER_NAME": "SuperKali", "GIT_COMMITTER_EMAIL": "hello@superkali.me"}
SUBJECT_PREFIX = re.compile(r"^(\[[^\]]*\]\s*|(FROMLIST|FROMGIT|UPSTREAM|BACKPORT|PENDING|ANDROID|WIP)\s*:\s*)+", re.I)
SUBJECT = re.compile(r"^Subject: (.+(?:\n[ \t]+\S.*)*)", re.M)
CHERRY = re.compile(r"\(cherry picked from commit ([0-9a-f]{12,40})\)")
VERSION = re.compile(r"(\d+)")


class NoSource(Exception):
    pass


@dataclass
class Candidate:
    sha: str
    subject: str
    author: str
    paths: list[str]
    patch_id: str = ""
    status: str = ""       # a model.Status value
    reason: str = ""
    evidence: str = ""
    ai: dict = field(default_factory=dict)
    review: dict = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    patch_file: str = ""
    url: str = ""            # link to the patch upstream when the sha is local (patch-dir sources)
    upstream_file: str = ""  # file name kept from a patch-dir source
    follows: str = ""        # "<source>:<file>:<upstream commit>" for a file-tree sync
    overlay: str = ""        # repo path of an overlay file synced from an overlay tree
    origin: str = ""         # repo of the commit when it is not the tracked source (mainline fixes)
    fixes: str = ""          # our patch file a mainline fix corrects
    compare: dict = field(default_factory=dict)  # why our copy differs from upstream (T8)
    kconfig: dict = field(default_factory=dict)  # options a defconfig-only commit turns on that our config lacks
    config_file: str = ""    # repo path of the kernel.config such a commit changes


@dataclass
class TrackResult:
    family: str
    target: str
    source: str
    repo: str
    branch: str
    tip: str
    base: str
    candidates: list[Candidate] = field(default_factory=list)
    merges: list[str] = field(default_factory=list)
    build_seconds: float = 0.0
    extra_files: list[str] = field(default_factory=list)  # repo files the PR carries besides the patches
    problems: list[str] = field(default_factory=list)     # what went wrong this run, for the status issue
    notes: list[str] = field(default_factory=list)        # worth knowing, does not keep the status issue open
    groups: list[dict] = field(default_factory=list)      # one pull request each, see groups.py
    bump: dict = field(default_factory=dict)              # the move to the newest stable release, see bump.prepare

    def by(self, status: str) -> list[Candidate]:
        return [c for c in self.candidates if c.status == status]


def norm_subject(subject: str) -> str:
    return " ".join(SUBJECT_PREFIX.sub("", subject).lower().split())


def _version_key(name: str) -> tuple[int, ...]:
    return tuple(int(x) for x in VERSION.findall(name))


def newest_branch(repo: str, pattern: str) -> tuple[str, str]:
    out = ls_remote("--heads", repo)
    heads = {line.split("refs/heads/", 1)[1]: line.split()[0] for line in out.splitlines() if "refs/heads/" in line}
    match = sorted((b for b in heads if re.match(pattern, b)), key=_version_key)
    if not match:
        raise RuntimeError(f"no branch in {repo} matches {pattern}")
    return match[-1], heads[match[-1]]


def _github_slug(url: str) -> str | None:
    m = re.match(r"https://github\.com/([^/]+/[^/.]+)", url)
    return m.group(1) if m else None


def ahead_by(repo: str, base_sha: str, branch: str) -> int | None:
    """Commits on branch after base, from the GitHub compare API. None if unknown."""
    slug = _github_slug(repo)
    if not slug:
        return None
    req = urllib.request.Request(f"https://api.github.com/repos/{slug}/compare/{base_sha}...{branch}",
                                 headers={"accept": "application/vnd.github+json", "user-agent": "qlp/1.0"})
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read())
    except Exception as e:
        log.warn(f"compare API failed ({e}), falling back to a capped fetch")
        return None
    if data.get("status") not in ("ahead", "identical"):
        log.warn(f"{branch} is {data.get('status')} relative to {base_sha[:12]}, not a plain branch on the tag")
        return None
    return int(data["ahead_by"])


def fetch_vendor(repo: str, branch: str, depth: int) -> str:
    local = f"refs/qlp/vendor/{branch}"
    git("-C", str(KERNEL_GIT), "fetch", "-q", f"--depth={depth}", "--no-tags", repo, f"+refs/heads/{branch}:{local}")
    return git("-C", str(KERNEL_GIT), "rev-parse", local)


def _patch_id(text: str) -> str:
    r = subprocess.run(["git", "patch-id", "--stable"], input=text, capture_output=True, text=True)
    return r.stdout.split()[0] if r.stdout.strip() else ""


def commit_info(sha: str) -> Candidate:
    meta = git("-C", str(KERNEL_GIT), "show", "-s", "--format=%s%x00%an <%ae>", sha).split("\0")
    paths = git("-C", str(KERNEL_GIT), "diff-tree", "--no-commit-id", "--name-only", "-r", sha).splitlines()
    show = subprocess.run(["git", "-C", str(KERNEL_GIT), "show", "--format=", sha], capture_output=True, text=True).stdout
    return Candidate(sha=sha, subject=meta[0], author=meta[1], paths=paths, patch_id=_patch_id(show))


def our_series(family: str, target: str) -> dict[str, set[str]]:
    """Identity keys of every patch we carry: normalized subjects, patch-ids and cherry-picked shas."""
    keys = {"subjects": set(), "patch_ids": set(), "shas": set()}
    for pf in ordered_patch_files(target_dir(family, target) / "archive"):
        text = Path(pf.full_file_path()).read_text(errors="replace")
        for m in SUBJECT.finditer(text):  # mail headers fold long subjects onto indented lines
            keys["subjects"].add(norm_subject(re.sub(r"\s*\n[ \t]+", " ", m.group(1))))
        keys["shas"] |= {s[:12] for s in CHERRY.findall(text)}
        pid = _patch_id(text)
        if pid:
            keys["patch_ids"].add(pid)
    return keys


def load_decisions(family: str, target: str, key: str = "ignore") -> list[dict]:
    return commands.load(family, target)[key]


def _ignored(c: Candidate, target: str, rules: list[dict]) -> str | None:
    for r in rules:
        if r.get("target") and r["target"] != target:
            continue
        if r.get("sha") or r.get("file"):
            if commands.matches(r, c):
                return r.get("reason", "ignored")
        elif r.get("subject") and norm_subject(r["subject"]) == norm_subject(c.subject):
            return r.get("reason", "ignored")
    return None


def boards_of(family: str, target: str) -> list[dict]:
    """The boards of the family built from this target: a board with a targets list is left out of the others."""
    return [b for b in load_family(family).get("boards", []) if target in b.get("targets", [target])]


def board_dt(family: str, target: str, work: Path) -> set[str]:
    """The device tree files of our boards: each dts plus every dtsi it includes."""
    seen: set[Path] = set()

    def scan(path: Path) -> None:
        if path in seen or not path.exists():
            return
        seen.add(path)
        for inc in re.findall(r'#include\s+"([^"]+\.dtsi)"', path.read_text(errors="replace")):
            scan(path.parent / inc)

    for board in boards_of(family, target):
        for src in dtb_sources(work, board["dtb"]):
            scan(src)
    return {str(p.relative_to(work)) for p in seen}


def dtb_sources(work: Path, dtb: str) -> list[Path]:
    """The .dts of a dtb, or for a dtb built from a base and overlays (name-dtbs := a.dtb b.dtbo in the Makefile)
    the .dts and .dtso of each part."""
    path = work / "arch/arm64/boot/dts" / dtb
    if path.with_suffix(".dts").exists():
        return [path.with_suffix(".dts")]
    makefile = path.parent / "Makefile"
    text = makefile.read_text(errors="replace") if makefile.exists() else ""
    m = re.search(rf"^{re.escape(path.stem)}-dtbs\s*:?=\s*(.+)$", text, re.M)
    parts = m.group(1).split() if m else []
    return [path.parent / (Path(x).stem + (".dtso" if x.endswith(".dtbo") else ".dts")) for x in parts]


def full_config(family: str, target: str, work: Path) -> dict[str, str]:
    """Our kernel.config expanded with olddefconfig, so symbols on by default are visible."""
    return build.olddefconfig(work, (target_dir(family, target) / "kernel.config").read_text())


class Profile(str):
    """The board profile sent to the AI, with .key: the curated part only, which keys the cached answers. The kernel
    tag and the device tree summary of the current tree stay out of the key, so a bump does not ask everything again."""

    key: str


def profile(family: str, target: str, base: str, chain: set[str], paths: list[str], work: Path | None = None) -> Profile:
    """What the AI knows about the boards: curated components, enabled device tree nodes, kernel, usual paths."""
    from .hwprofile import board_profile

    boards = boards_of(family, target)
    usual = f"usual paths for this family: {', '.join(paths)}"
    out = Profile("\n".join([f"kernel: {target} branch on {base}", *(board_profile(family, b, work) for b in boards), usual]))
    out.key = "\n".join([*(board_profile(family, b, None) for b in boards), usual])
    return out


def _bump_plan(family: str, target: str, job: tuple, old: dict[str, str], kept: dict, gone: set) -> "bump.BumpPlan":
    """bump.prepare, kept in the memo by its inputs: the release, our archive and what the open pull request did.
    A plan that waited for the AI budget is not kept, the next run tries again."""
    from .ai import memo
    from .ai.config import load_config
    from .ai.tasks import prompt_hash

    cfg = load_config()
    archive = target_dir(family, target) / "archive"
    files = sorted(f for f in archive.rglob("*") if f.is_file())
    content = memo.key(*(f"{f.relative_to(archive)}\0{f.read_bytes().hex()}" for f in files))
    ai = f"{cfg.mode}:{bool(cfg.api_key)}:{cfg.model_for('resolve')}:{prompt_hash('T3', cfg.prompt_version)}"
    k = memo.key("bump", family, target, *job, fetch_base(None, job[1]), content,
                 json.dumps(kept, sort_keys=True), json.dumps(sorted(gone)), ai)
    book = memo.Memo(REPO_ROOT / ".cache" / "ai")
    hit = book.get("bump", k)
    # the review reads the plan's commits, a plan without them or whose commits are gone is made again
    if hit and hit.get("tip") and "series" in hit and _has(hit["tip"]):
        log.ok("same release, archive and pull request as a previous run, its plan is reused")
        return _log_notes(bump.BumpPlan(**hit))
    plan = bump.prepare(family, target, *job, old, IDENTITY, _resolver(family, target), mbox_safe, kept, gone)
    if not any("budget ran out" in why for why in plan.manual.values()):
        book.put("bump", k, asdict(plan))
    return _log_notes(plan)


def _log_notes(plan):
    for f, r in plan.resolved.items():
        for n in r.get("notes") or []:
            log.info(f"rebased {f}: {n}")
    return plan


def _has(sha: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=KERNEL_GIT, capture_output=True).returncode == 0


def _resolver(family: str, target: str):
    """Task T3 for a patch that git cannot merge on the new base. None when the AI is off."""
    from .ai import harness
    from .ai.tasks import Task

    cfg = ai_config()
    if not (cfg.mode == "ci" and cfg.api_key):
        return None
    left = [cfg.bump_max_calls]

    def resolve(name: str, patch_text: str, files: dict[str, str], old_base: str, new_base: str):
        if cfg.bump_max_calls:
            if left[0] <= 0:
                return ("deferred", {}, [], "low")
            left[0] -= 1
        task = Task("T3", prompt_version=cfg.prompt_version, id=f"bump-{family}-{target}-{name}", files=files,
                    allowed_write=list(files), meta={"upstream_patch": patch_text},
                    fields={"FAMILY": family, "TARGET": target, "OLD_BASE": old_base, "NEW_BASE": new_base, "PATCH_NAME": name,
                            "UPSTREAM_PATCH": patch_text, "OUR_LOG": "Not available, only the two releases are fetched."})
        out = harness.run(task, cfg, REPO_ROOT / ".cache" / "ai")
        data = out.data or {}
        merged = out.report.files if out.report and out.status == "resolved" else {}
        notes = (data.get("notes") or [])[:5] + [f"{f.code}: {f.message}" for f in (out.report.findings if out.report else [])][:3]
        return (out.status, merged, notes, data.get("confidence", "low"))

    return resolve


def _config_picks(res: TrackResult, work: Path, family: str, target: str, dry_run: bool) -> None:
    """Defconfig-only picks: their options go in kernel.config, kept only when olddefconfig keeps them."""
    picks = [c for c in res.by("picked") if c.kconfig]
    if not picks:
        return
    path = target_dir(family, target) / "kernel.config"
    options = {k: v for c in picks for k, v in c.kconfig.items()}
    try:
        text, dropped = kconfig.apply(path, options, work)
    except Exception as e:
        for c in picks:
            c.status, c.reason = Status.BUILD_FAILED, f"kernel.config check failed: {log.redact(str(e))[:200]}"
        return
    for c in picks:
        lost = [k for k in c.kconfig if k in dropped]
        c.kconfig = {k: v for k, v in c.kconfig.items() if k not in dropped}
        if not c.kconfig:
            c.status, c.reason = Status.BUILD_FAILED, f"olddefconfig drops {', '.join(f'CONFIG_{k}' for k in lost)} (unknown symbol or unmet dependency)"
            continue
        c.config_file = str(path.relative_to(REPO_ROOT))
        if lost:
            c.reason += f" olddefconfig drops {', '.join(f'CONFIG_{k}' for k in lost)}."
    if any(c.status == "picked" for c in picks) and not dry_run:
        path.write_text(text)
    log.ok(f"kernel.config: {len(options) - len(dropped)} options set, {len(dropped)} dropped by olddefconfig")


def _split(res: TrackResult, applied: list, texts: dict[str, str], work: Path, series: str, archive: Path, base_sha: str,
           family: str, target: str, fam: dict, cfg) -> None:
    """One pull request per series or topic. Each group is exported on the series alone, so it merges without the others."""
    picked = [c for c in res.candidates if c.status == "picked"]
    if not picked:
        return
    local = {c.sha: sha for c, sha in applied}
    plan, alone = groups.standalone(groups.plan(picked, work), local, work, series, IDENTITY)
    if len(plan) > 1:
        repo = gitpython.Repo(work)
        for sha, commit in alone.items():
            texts[sha] = mbox_safe(export_commit_as_patch(repo, commit))
        by = {c.sha: c for c in picked}
        for g in plan:
            mine = {by[s].patch_file: texts[s] for s in g.shas if s in local}
            bad = _verify_order(family, target, base_sha, archive, mine) if mine else set()
            for s in g.shas:
                if s in local and by[s].patch_file in bad:
                    by[s].status, by[s].reason = Status.ORDER_FAILED, "does not apply alone in the order Armbian applies the patches"
                    _problem(res, f"{by[s].patch_file}: {by[s].reason}")
            g.shas = [s for s in g.shas if by[s].status == "picked"]
        plan = [g for g in plan if g.shas]
    by = {c.sha: c for c in res.candidates}
    boards = ", ".join(b.get("title", b["dtb"]) for b in boards_of(family, target))
    describe.describe(plan, by, family, boards, work, cfg, REPO_ROOT / ".cache" / "ai")
    res.groups = [g.as_dict() for g in plan]
    rows = [[str(len(g.shas)), g.id, escape(g.title), g.described_by] for g in plan]
    ailog.section("Pull requests", f"{len(plan)} groups, each one applies on our series alone")
    ailog.table([("picks", {"min_width": 5}), ("branch", {"style": "dim", "max_width": 44, "overflow": "ellipsis"}),
                 ("title", {"max_width": 70, "overflow": "ellipsis"}), ("text", {"style": "dim"})], rows)


FROM_LINE = re.compile(r"^From ", re.M)


def mbox_safe(text: str) -> str:
    """Escape message lines that start with "From ", which the mbox parser Armbian uses reads as a new patch."""
    head, sep, rest = text.partition("\n---\n")
    first, nl, msg = head.partition("\n")
    return first + nl + FROM_LINE.sub(">From ", msg) + sep + rest


def _patch_name(work: Path, number: int, commit: str = "HEAD") -> str:
    with tempfile.TemporaryDirectory() as tmp:
        out = git("format-patch", "-1", f"--start-number={number}", "-o", tmp, commit, cwd=work)
        return Path(out.splitlines()[-1]).name


def _meaningful(line: str) -> bool:
    return len(line) >= 12 and any(ch.isalnum() for ch in line)


def _count(work: Path, rev: str, path: str, line: str) -> int:
    r = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=work, capture_output=True, text=True, errors="replace")
    return sum(1 for l in r.stdout.splitlines() if l.strip() == line) if r.returncode == 0 else 0


def in_base(work: Path, sha: str) -> bool:
    """The commit's change is already in our tree in another form: every meaningful line it adds is there as many more
    times as in its own parent, or for a pure removal, every line it removes is gone. A stable release that took the
    upstream version of a vendor fix makes the pick conflict on context although nothing is missing."""
    diff = git("show", "--format=", "--no-renames", sha, cwd=work)
    added: dict[tuple[str, str], int] = {}
    removed: dict[tuple[str, str], int] = {}
    old = new = None
    for l in diff.splitlines():
        if l.startswith("--- "):
            old = l[6:] if l.startswith("--- a/") else None
        elif l.startswith("+++ "):
            new = l[6:] if l.startswith("+++ b/") else None
        elif l.startswith("+") and new and _meaningful(l[1:].strip()):
            added[(new, l[1:].strip())] = added.get((new, l[1:].strip()), 0) + 1
        elif l.startswith("-") and old and _meaningful(l[1:].strip()):
            removed[(old, l[1:].strip())] = removed.get((old, l[1:].strip()), 0) + 1
    if added:
        return all(_count(work, "HEAD", f, l) >= _count(work, f"{sha}^", f, l) + n for (f, l), n in added.items())
    if removed:
        return all(_count(work, "HEAD", f, l) <= max(0, _count(work, f"{sha}^", f, l) - n) for (f, l), n in removed.items())
    return False


def pick_all(queue: list, work: Path, series: str, limit: int, family: str, target: str, mark: bool = True) -> list:
    """Cherry-pick the queue onto the series commit in order. Returns (candidate, local sha) for each one applied."""
    git("reset", "-q", "--hard", series, cwd=work)
    env = {**os.environ, **IDENTITY}
    applied = []
    blocked: dict[str, str] = {}  # file -> sha of the conflicting commit that last touched it
    for c in queue:
        c.status, c.conflicts = "picked", []
        waits = sorted({blocked[p] for p in c.paths if p in blocked})
        if waits:
            c.status, c.reason = Status.WAITS, f"waits for {', '.join(w[:12] for w in waits)} (same files)"
            c.conflicts = [p for p in c.paths if p in blocked]
            blocked.update({p: c.sha for p in c.paths})
            continue
        if len(applied) >= limit:
            c.status, c.reason = "pending", f"over the {limit} patch limit for one run"
            continue
        x = ["-x"] if (mark or c.origin) and not c.url and not c.follows else []  # local shas mean nothing to readers
        r = subprocess.run(["git", "-c", "merge.conflictStyle=zdiff3", "cherry-pick", *x, "-s", c.sha],
                           cwd=work, capture_output=True, text=True, env=env)
        if r.returncode != 0:
            status = git("status", "--porcelain", cwd=work)
            conflicts = [l[3:] for l in status.splitlines() if l[:2] in ("UU", "AA", "DU", "UD", "AU", "UA")]
            subprocess.run(["git", "cherry-pick", "--abort"], cwd=work, capture_output=True)
            if not conflicts and ("empty" in r.stdout + r.stderr or "nothing to commit" in r.stdout + r.stderr):
                c.status, c.reason = "carried", "already in our tree"
                continue
            if conflicts and in_base(work, c.sha):
                c.status, c.reason = "carried", "already in our tree in another form, the pick only conflicts on context"
                continue
            c.status, c.conflicts = Status.CONFLICT, conflicts
            blocked.update({p: c.sha for p in c.paths})
            c.reason = f"conflicts in {', '.join(conflicts) or 'unknown files'}"
            continue
        applied.append((c, git("rev-parse", "HEAD", cwd=work)))
    log.ok(f"{len(applied)} applied, {sum(1 for c in queue if c.status == 'conflict')} conflicts or waiting")
    return applied


def picks_table(queue: list, applied: list, res: TrackResult) -> None:
    ailog.section("Cherry-pick and build")
    built = f"built in {ailog.duration(res.build_seconds)}" if res.build_seconds else "build check skipped"
    rows = [["[green]applied[/]", "", f"[bold]{len(applied)} commits[/]", built]]
    for c in queue:
        if c.status in CONFLICTS:
            waits = c.status == Status.WAITS
            rows.append(["[dim]waits[/]" if waits else f"[yellow]{c.status.replace('_', ' ')}[/]", c.sha[:12], escape(c.subject),
                         escape(c.reason.removeprefix("conflicts in ").replace(" (same files)", ""))])
        elif c.status == "carried":
            rows.append(["[dim]in tree[/]", c.sha[:12], escape(c.subject), "already in our tree"])
    pending = sum(1 for c in queue if c.status == "pending")
    if pending:
        rows.append(["[yellow]pending[/]", "", f"{pending} commits", f"over the {MAX_PER_RUN} patch limit, next run"])
    ailog.table([("status", {"min_width": 10}), ("commit", {"style": "dim", "min_width": 12}),
                 ("subject", {"max_width": 64, "overflow": "ellipsis"}), ("detail", {"style": "dim", "max_width": 50, "overflow": "ellipsis"})], rows)


def summary(res: TrackResult, cfg, state: Path) -> None:
    """Totals of the run, printed last and copied to the job summary."""
    from .ai.harness import Budget
    import datetime as dt

    ailog.section("Summary")
    a, r = ailog.totals("assessment"), ailog.totals("review")
    verdict = {v: sum(1 for c in res.candidates if c.review.get("verdict") == v) for v in ("ok", "concern", "block")}
    rows = [["assessment", str(a.calls), ailog.tokens(a.output), ailog.duration(a.seconds),
             f"[green]{len(res.by('picked')) + sum(1 for c in res.candidates if c.status in CONFLICTS)} take[/]  [yellow]{len(res.by('maybe'))} maybe[/]  "
             f"[dim]{len(res.by('skipped'))} skip[/]"],
            ["cherry-pick", "", "", ailog.duration(res.build_seconds) if res.build_seconds else "",
             f"[green]{sum(1 for c in res.candidates if c.patch_file)} applied[/]  [yellow]{sum(1 for c in res.candidates if c.status in CONFLICTS)} conflict or waiting[/]  "
             f"[dim]{len(res.by('pending'))} pending[/]"],
            ["review", str(r.calls), ailog.tokens(r.output), ailog.duration(r.seconds),
             f"[green]{verdict['ok']} ok[/]  [yellow]{verdict['concern']} concern[/]  [red]{verdict['block']} block[/]"]]
    k = ailog.totals("compare")
    if k.calls:
        why = [i["verdict"] for c in res.candidates for i in (c.compare or {}).get("items", [])]
        rows.append(["differences", str(k.calls), ailog.tokens(k.output), ailog.duration(k.seconds),
                     f"[green]{why.count('keep-ours')} keep ours[/]  [yellow]{why.count('take-theirs')} take theirs[/]  "
                     f"[cyan]{why.count('merge-both')} merge[/]  [red]{why.count('unsure')} unsure[/]"])
    if a.wasted or r.wasted or k.wasted:
        rows.append(["[dim]wasted[/]", "", f"[yellow]{ailog.tokens(a.wasted + r.wasted + k.wasted)}[/]", "",
                     f"[dim]{a.cut + r.cut + k.cut} replies cut at the limit or rejected[/]"])
    ailog.table([("step", {}), ("calls", {"justify": "right"}), ("tokens out", {"justify": "right"}), ("time", {"justify": "right"}),
                 ("result", {})], rows, rounded=True)
    budget = Budget(cfg, state / "usage" / f"{dt.date.today():%Y-%m}.jsonl")
    from .ai import quota
    q = quota.fetch(cfg, fresh=True)
    log.console.print(f"AI calls in the last {cfg.window_hours} hours [bold]{budget.in_window()}[/]"
                      + (f" of {cfg.max_calls_per_window}" if cfg.max_calls_per_window else "") + (f" · {q.describe()}" if q else ""))
    plain = [[re.sub(r"\[/?[^\]]*\]", "", cell) for cell in row] for row in rows]
    ailog.step_summary("### " + f"{res.family}/{res.target} against {res.branch}\n\n| step | calls | tokens out | time | result |\n"
                       "|:--|--:|--:|--:|:--|\n" + "\n".join("| " + " | ".join(r) + " |" for r in plain) + "\n")


@dataclass
class Run:
    """What the phases of one track() run hand to each other."""
    family: str
    target: str
    fam: dict
    tconf: dict
    source: dict
    lock: dict
    dry_run: bool
    limit: int
    check_build: bool
    rng: object = None
    vbase: str = ""
    vtip: str = ""
    branch: str = ""
    merges: list = field(default_factory=list)
    shas: list = field(default_factory=list)
    res: TrackResult | None = None
    base_sha: str = ""
    work: Path | None = None
    series: str = ""
    applied: object = None  # the series as apply_series left it
    float_base: bool = False
    tip: str = ""
    refresh_from: str | None = None
    ours: dict = field(default_factory=dict)
    chain: list = field(default_factory=list)
    config: dict = field(default_factory=dict)
    rules: list = field(default_factory=list)
    archive_dir: Path | None = None
    lock_updates: dict = field(default_factory=dict)
    overlay_data: dict = field(default_factory=dict)
    cfg: object = None
    prof: str = ""
    picks: list = field(default_factory=list)  # (candidate, local sha) pairs that survived build and review


def _discover(run: Run) -> None:
    """The commits to look at: a patch folder applied on its release, or the newest vendor branch."""
    family = run.family
    source = run.source
    rng = None
    if source["kind"] == "patch-dir":
        with log.group(f"Apply the {source['id']} patch folder on the release it targets"):
            rng = patchdir.build(source, family)
            vbase, vtip, branch, merges = rng.base, rng.tip, rng.label, []
            shas = git("-C", str(KERNEL_GIT), "rev-list", "--reverse", f"{vbase}..{vtip}").splitlines()
            for name, why in rng.failed.items():
                log.info(f"{name} does not apply on {rng.release}: {why}")
    else:
        with log.group(f"Find the newest {source['id']} branch"):
            branch, tip = newest_branch(source["repo"], source["branch_pattern"])
            tag = "v" + ".".join(str(n) for n in _version_key(branch))
            log.info(f"{source['repo']} {branch} at {tip[:12]}, starts from {tag}")

        with log.group(f"Fetch {tag} and {branch}"):
            vbase = fetch_base(None, f"tag:{tag}")
            n = ahead_by(source["repo"], vbase, branch)
            depth = (n + 1) if n is not None else 1500
            log.info(f"{branch} is {n if n is not None else 'an unknown number of'} commits ahead of {tag}, fetching depth {depth}")
            vtip = fetch_vendor(source["repo"], branch, depth)
            merges = git("-C", str(KERNEL_GIT), "rev-list", "--merges", f"{vbase}..{vtip}").splitlines()
            shas = git("-C", str(KERNEL_GIT), "rev-list", "--reverse", "--no-merges", "--topo-order", f"{vbase}..{vtip}").splitlines()
            log.ok(f"{len(shas)} commits to look at, {len(merges)} merges")
    run.rng = rng
    run.vbase = vbase
    run.vtip = vtip
    run.branch = branch
    run.merges = merges
    run.shas = shas


def _watch_versions(run: Run) -> None:
    """Versions moving under the fixed patterns of family.yaml become problems or notes."""
    res = run.res
    lock = run.lock
    source = run.source
    branch = run.branch
    rng = run.rng
    try:  # versions moving under the fixed patterns of family.yaml
        probs, notes = watch.stable(lock["KERNELBRANCH"])
        probs += watch.vendor(source, branch) if source["kind"] == "vendor-branch" else []
        notes += watch.rocknix(rng.release, lock["KERNELBRANCH"]) if rng else []
        for text in probs:
            _problem(res, text)
        for text in notes:
            res.notes.append(text)
            log.info(text)
    except Exception as e:
        _problem(res, f"the version check failed: {log.redact(str(e))[:200]}")


def _build_series(run: Run) -> None:
    """Our series on its base, one commit per patch, and what the board builds from it."""
    family = run.family
    target = run.target
    lock = run.lock
    with log.group(f"Build our series on {lock['KERNELBRANCH']}"):
        base_sha = fetch_base(lock.get("KERNELSOURCE"), lock["KERNELBRANCH"])
        work = worktree(f"track-{family}-{target}", base_sha)
        env_id = {**os.environ, **IDENTITY}

        def commit_each(name: str, patch) -> None:  # one commit per patch file, so blame can name the patch behind a line
            paths = sorted(set(getattr(patch, "all_file_names_touched", []) + getattr(patch, "renamed_file_names_source", [])))
            if paths:
                subprocess.run(["git", "add", "-A", "--", *paths], cwd=work, capture_output=True)
            subprocess.run(["git", "commit", "-q", "--no-verify", "--allow-empty", "-m", f"patch: {name}"], cwd=work,
                           capture_output=True, env=env_id)

        applied = apply_series(family, target, work, after_each=commit_each)
        float_base = bump.floating(lock["KERNELBRANCH"], lock.get("KERNELSOURCE"))
        tip = bump.version_of(work) if float_base else ""
        refresh_from = None
        if applied.failed and float_base:  # a new stable release broke a patch: work on the last good one, refresh after
            refresh_from = bump.last_good(family, target, tip)
            if refresh_from:
                log.warn(f"our series does not apply on {lock['KERNELBRANCH']} at {tip}, working on {refresh_from}",
                         title=f"{family}/{target}")
                base_sha = fetch_base(None, f"tag:{refresh_from}")
                work = worktree(f"track-{family}-{target}", base_sha)
                applied = apply_series(family, target, work, after_each=commit_each)
        if applied.failed:  # a floating base (linux-7.3.y) took one of our patches upstream, or moved its context
            drop, rebase = bump.classify(work, target_dir(family, target) / "archive", applied.failed)
            raise RuntimeError(f"our series does not apply on {lock['KERNELBRANCH']}: "
                               + "; ".join(x for x in (f"already upstream, drop: {', '.join(drop)}" if drop else "",
                                                       f"needs a rebase: {', '.join(rebase)}" if rebase else "") if x))
        bare = bare_files(work, target_dir(family, target) / "archive")
        if bare:  # dt/ and overlay/ files plus the DT Makefile, committed apart so blame can name them
            git("add", "-A", cwd=work)
            subprocess.run(["git", "commit", "-q", "--no-verify", "-m", "patch: dt and overlay files of the archive"], cwd=work,
                           check=True, env=env_id)
            log.info(f"{len(bare)} bare DT and overlay files copied")
        git("add", "-A", cwd=work)
        subprocess.run(["git", "commit", "-q", "--no-verify", "--allow-empty", "-m", f"{family}/{target} series"], cwd=work,
                       check=True, env={**os.environ, **IDENTITY})
        series = git("rev-parse", "HEAD", cwd=work)
        log.ok(f"{applied.applied} patches applied on {base_sha[:12]}, series commit {series[:12]}")
        ours = our_series(family, target)
        chain = board_dt(family, target, work)
        config = full_config(family, target, work)
        log.info(f"{len(ours['subjects'])} subjects, {len(ours['shas'])} cherry-picked shas, "
                 f"{len(chain)} DT files, {sum(1 for v in config.values() if v in ('y', 'm'))} config symbols on")
    run.base_sha = base_sha
    run.work = work
    run.series = series
    run.applied = applied
    run.float_base = float_base
    run.tip = tip
    run.refresh_from = refresh_from
    run.ours = ours
    run.chain = chain
    run.config = config


def _prepare_bump(run: Run) -> None:
    """A newer release or a refreshed floating branch: the bump plan for its pull request."""
    family = run.family
    target = run.target
    res = run.res
    lock = run.lock
    applied = run.applied
    float_base = run.float_base
    refresh_from = run.refresh_from
    tip = run.tip
    base_sha = run.base_sha
    series = run.series
    work = run.work
    try:  # a pinned tag moves to the newest release, a floating branch gets its patches refreshed: one pull request
        kb, newer = lock["KERNELBRANCH"], bump.newest(lock["KERNELBRANCH"])
        fuzz = any("needs_rebase" in t for t in applied.problems.values())
        job = (kb, f"tag:{newer}", newer, "bump") if newer else \
            (f"tag:{refresh_from}" if refresh_from else kb, kb, tip, "refresh") if float_base and (refresh_from or fuzz) else None
        if job:
            log_lines = git("log", "--format=%H %s", f"{base_sha}..{series}", cwd=work).splitlines()
            old = {l.split(" ", 2)[2]: l.split(" ", 1)[0] for l in log_lines if l.split(" ", 2)[1:2] == ["patch:"]}
            with log.group(f"Prepare the series for {job[2]}"):
                kept, gone = bump.from_branch(family, target) if bump.fetch_open(family, target) else ({}, set())
                if kept or gone:
                    log.info(f"the open pull request already changed {', '.join(kept) or '-'} and dropped {', '.join(gone) or '-'}")
                plan = _bump_plan(family, target, job, old, kept, gone)
            res.bump = asdict(plan)
            res.notes.append(f"{plan.kind}: {plan.summary()}")
    except Exception as e:
        _problem(res, f"the bump preparation failed: {log.redact(str(e))[:200]}")


def _sort_candidates(run: Run) -> None:
    """Every new commit gets a status from the cheap filters: carried, ignored, skipped or assess."""
    family = run.family
    target = run.target
    res = run.res
    rng = run.rng
    shas = run.shas
    source = run.source
    ours = run.ours
    config = run.config
    work = run.work
    chain = run.chain
    rules = load_decisions(family, target)
    archive_dir = target_dir(family, target) / "archive"
    with log.group("Sort the candidates"):
        if rng:  # a patch that does not apply on the release ROCKNIX targets is listed, not proposed
            for name, why in rng.failed.items():
                if (archive_dir / name).exists():
                    continue
                c = Candidate(sha=hashlib.sha1(name.encode()).hexdigest(), subject=name, author="", paths=[],
                              upstream_file=name, url=rng.file_urls.get(name, ""))
                ign = _ignored(c, target, rules)
                if ign:
                    c.status, c.reason = "ignored", ign
                elif why.startswith("changes nothing"):
                    c.status, c.reason = "skipped", f"{why}, already in the release"
                else:
                    c.status, c.reason = Status.CONFLICT, f"does not apply on {rng.release} with the shared patches: {why}"
                res.candidates.append(c)
        for sha in shas:
            c = commit_info(sha)
            res.candidates.append(c)
            why = _ignored(c, target, rules)
            if rng:
                c.url, c.upstream_file = rng.urls.get(sha, ""), rng.files.get(sha, "")
                ours_file = archive_dir / c.upstream_file if c.upstream_file else None
                if not why and ours_file and ours_file.exists():
                    diff = subprocess.run(["git", "-C", str(KERNEL_GIT), "show", "--format=", sha], capture_output=True, text=True).stdout
                    if patchdir.change_id(diff) == patchdir.change_id(ours_file.read_text(errors="replace")):
                        c.status, c.reason = "carried", "same file, same change"
                    else:
                        c.status, c.reason = "maybe", f"{source['id']} changed {c.upstream_file} since our copy, compare by hand"
                    continue
            if why:
                c.status, c.reason = "ignored", why
            elif sha[:12] in ours["shas"] or c.patch_id in ours["patch_ids"]:
                c.status, c.reason = "carried", "same commit or same diff"
            elif norm_subject(c.subject) in ours["subjects"]:
                c.status, c.reason = "carried", "same subject"
            elif kconfig.only_defconfig(c.paths):  # Armbian builds from kernel.config, a defconfig hunk changes nothing
                want = kconfig.wanted(git("-C", str(KERNEL_GIT), "show", "--format=", sha))
                c.kconfig = kconfig.missing(want, config)
                if not want:
                    c.status, c.reason = "skipped", "defconfig change that turns nothing on"
                elif not c.kconfig:
                    c.status, c.reason = "carried", f"kernel.config already has {', '.join(sorted(want))}"
                else:
                    c.evidence = (f"only arch/*/configs, which Armbian does not read. Our kernel.config lacks "
                                  f"{', '.join(f'CONFIG_{k}={v}' for k, v in c.kconfig.items())}: taking it sets them there")
                    c.status, c.reason = "assess", c.evidence
            else:
                msg = git("-C", str(KERNEL_GIT), "show", "-s", "--format=%B", sha)
                ev = evidence.collect(c.paths, msg, work, config, chain, ours["subjects"], norm_subject)
                c.evidence = ev.summary()
                verdict, why = ev.verdict()
                if verdict == "skip" and all(p.startswith(relevance.OTHER_ARCH + relevance.NOISE) for p in c.paths):
                    why = "other architectures or test-only files"
                c.status, c.reason = ("skipped", why) if verdict == "skip" else ("assess", c.evidence)
        counts = {s: len(res.by(s)) for s in ("carried", "ignored", "skipped", "assess")}
        log.ok(", ".join(f"{v} {k}" for k, v in counts.items()))
    run.rules = rules
    run.archive_dir = archive_dir


def _extra_sources(run: Run) -> None:
    """Overlays and followed files from the file-tree sources, each one a candidate."""
    family = run.family
    target = run.target
    res = run.res
    tconf = run.tconf
    rules = run.rules
    work = run.work
    series = run.series
    check_build = run.check_build
    lock_updates: dict[str, dict] = {}
    overlay_data: dict[str, str] = {}
    for ft in [s for s in tconf["sources"] if s["kind"] == "file-tree" and not s.get("target")]:
        if not ft.get("ref"):  # the Arduino overlays live in its kernel branch and come with its patches
            continue
        try:
            with log.group(f"Sync the {ft['id']} overlays"):
                ochanges, records = overlays.sync(ft, family, target)
                errors = overlays.check(work, [b["dtb"] for b in boards_of(family, target)], _overlay_target(target_dir(family, target)),
                                        ochanges) if check_build and build.available() else {}
                git("checkout", "-q", "--detach", "--force", series, cwd=work)
                git("clean", "-q", "-fd", cwd=work)
        except Exception as e:  # an extra source must never stop the backports
            _problem(res, f"{ft['id']} could not be synced: {log.redact(str(e))[:300]}")
            continue
        lock_updates.setdefault(f"{ft['id']}/{target}", {}).update(records)
        for ch in ochanges:
            c = Candidate(sha=filetree.synthetic_sha(f"{ft['id']}/{target}/{ch.name}"), author=ft["id"], paths=[ch.path],
                          subject=f"overlay: {ch.name}: {ch.action} from {ft['id']}", url=ch.url, overlay=ch.path,
                          follows=f"{ft['id']}/{target}:{ch.name}:{ch.theirs}", reason=ch.reason)
            if ch.name in errors:
                c.status, c.reason = Status.BUILD_FAILED, f"does not build or apply: {errors[ch.name]}"
            elif ch.data:
                c.status = "picked"
                overlay_data[c.sha] = ch.data
            else:
                c.status = "maybe"
            ign = _ignored(c, target, rules)
            if ign:
                c.status, c.reason = "ignored", ign
            res.candidates.append(c)
    for ft in [s for s in tconf["sources"] if s["kind"] == "file-tree" and s.get("target")]:
        try:
            with log.group(f"Follow the {ft['id']} files"):
                changes, records = filetree.follow(ft, family, work, series, {**os.environ, **IDENTITY})
        except Exception as e:  # an extra source must never stop the backports
            _problem(res, f"{ft['id']} could not be followed: {log.redact(str(e))[:300]}")
            git("checkout", "-q", "--detach", "--force", series, cwd=work)
            continue
        lock_updates.setdefault(ft["id"], {}).update(records)
        for ch in changes:
            c = Candidate(sha=ch["sha"] or filetree.synthetic_sha(ch["name"]), author=ft["id"], paths=[ch["target"]],
                          subject=f"arm64: dts: qcom: {Path(ch['name']).stem}: sync with {ft['id']}",
                          status=ch["status"], reason=ch["reason"], url=ch["url"], follows=f"{ft['id']}:{ch['name']}:{ch['theirs']}")
            ign = _ignored(c, target, rules)
            if ign:
                c.status, c.reason = "ignored", ign
            res.candidates.append(c)
    run.lock_updates = lock_updates
    run.overlay_data = overlay_data


def _mainline_fixes(run: Run) -> None:
    """Mainline fixes for patches we carry come first, a fix for code we ship needs no assessment."""
    family = run.family
    target = run.target
    res = run.res
    lock = run.lock
    try:  # mainline fixes for patches we carry come first, a fix for code we ship needs no assessment
        known = {norm_subject(c.subject) for c in res.candidates}
        mm = lock.get("KERNEL_MAJOR_MINOR") or ".".join(map(str, watch.base_version(lock["KERNELBRANCH"])[:2]))
        with log.group("Look for mainline fixes of our patches"):
            found = fixes.find(family, target, f"v{mm}", norm_subject, known)
            front = []
            for sha, subject, patch in found:
                if subject.startswith("Revert \""):  # mainline took it back: ours should go, not gain a revert
                    _problem(res, f"mainline reverted {patch} in {sha[:12]} ({subject[:120]}), consider dropping it")
                    continue
                if not fixes.fetch(sha):
                    continue
                c = commit_info(sha)
                c.origin, c.fixes = fixes.MAINLINE, patch
                c.status, c.reason = "picked", f"mainline fix for {patch}"
                front.append(c)
                log.info(f"{sha[:12]} {subject}: fixes {patch}")
            res.candidates[:0] = front
            log.ok(f"{len(front)} mainline {'fix' if len(front) == 1 else 'fixes'} for our patches")
            up = fixes.landed(family, target, norm_subject)
            if up:
                res.notes.append(f"{len(up)} of our patches are in mainline after v{mm} and go away with the next major: "
                                 f"{', '.join(up)}")
    except Exception as e:
        _problem(res, f"the mainline fixes scan failed: {log.redact(str(e))[:200]}")


def _maintainer_decisions(run: Run) -> None:
    """/skip and /take comments and the recorded decisions override the filters."""
    family = run.family
    target = run.target
    res = run.res
    dry_run = run.dry_run
    try:  # /skip and /take comments on the bot PR
        cmds = commands.read(family, target)
    except Exception as e:
        cmds = []
        log.warn(f"could not read the PR comments: {log.redact(str(e))[:200]}", title=f"{family}/{target}")
    if cmds and not dry_run and commands.apply(family, target, res.candidates, cmds):
        res.extra_files.append(str(commands.decisions_path(family, target).relative_to(REPO_ROOT)))
    elif cmds and dry_run:
        log.info(f"{len(cmds)} maintainer commands found, not recorded in a dry run")
    ignore, take = load_decisions(family, target), load_decisions(family, target, "take")
    for c in res.candidates:
        if c.status in ("assess", "maybe", "skipped", "pending", "picked") or c.status in CONFLICTS:
            why = _ignored(c, target, ignore)
            if why:
                c.status, c.reason = "ignored", why
            elif c.status in ("assess", "maybe", "skipped") and _ignored(c, target, take):
                c.status, c.reason = "picked", f"taken by the maintainer: {_ignored(c, target, take)}"


def _assess_candidates(run: Run) -> None:
    """The AI decides what the filters could not."""
    family = run.family
    target = run.target
    res = run.res
    lock = run.lock
    chain = run.chain
    source = run.source
    work = run.work
    cfg = ai_config()
    if cfg.mode == "ci" and not cfg.api_key:
        _problem(res, f"the AI key {cfg.api_key_env} is not set, nothing was assessed or reviewed")
    prof = profile(family, target, lock["KERNELBRANCH"], chain, source.get("paths", []), work)
    ailog.section("AI assessment", f"{cfg.model_for('triage')} · {len(res.by('assess'))} commits the filters could not decide")
    titles = ", ".join(b.get("title", b["dtb"]) for b in boards_of(family, target))
    log.console.print(f"[dim]board profile:[/] {titles} · {sum(1 for l in prof.splitlines() if l.startswith('  - '))} components · "
                      f"{len(prof.splitlines())} lines, sent with every call")
    with log.group("Board profile sent to the AI"):
        log.console.print(prof, markup=False, highlight=False)
    to_assess = res.by("assess")

    def tools():
        from .ai.agent import Toolbox, web_tools
        return Toolbox(work, f"{run.vbase}..{run.vtip}" if run.vbase else "", web_tools(cfg), cfg.web_calls_per_run,
                       series=run.series, armbian_dir=f"patch/kernel/{lock['KERNELPATCHDIR']}")

    try:
        answers = assess(to_assess, family, lock["KERNELBRANCH"], prof, cfg, REPO_ROOT / ".cache" / "ai",
                         tools=tools if cfg.review_tools and cfg.api == "anthropic" else None, paths=source.get("paths", []))
    except Exception as e:  # the commits wait for the next run, the rest of the run goes on
        _problem(res, f"the AI assessment stopped: {log.redact(str(e))[:300]}")
        answers = {}
    if to_assess and not answers and cfg.mode == "ci" and cfg.api_key:
        _problem(res, f"the AI answered none of the {len(to_assess)} commits to assess (quota, rate limit, key or network)")
    needed = {d for a in answers.values() if a["decision"] == "take" for d in a.get("depends_on", []) if len(d) >= 7}
    for c in to_assess:
        a = answers.get(c.sha)
        if not a:
            c.status, c.reason = "pending", "waiting for the AI assessment"
            continue
        c.ai = a
        if a["decision"] == "take":
            c.status, c.reason = "picked", a["reason"]
        elif any(c.sha.startswith(d) or d.startswith(c.sha[:12]) for d in needed):
            c.status, c.reason = "picked", f"needed by a commit we take. {a['reason']}"
        else:
            c.status, c.reason = ("maybe" if a["decision"] == "maybe" else "skipped"), a["reason"]
    counts = {s: len(res.by(s)) for s in ("picked", "maybe", "skipped", "pending")}
    log.ok(", ".join(f"{v} {k}" for k, v in counts.items()))
    run.cfg = cfg
    run.prof = prof


def _pick_build_review(run: Run) -> list:
    """Cherry-pick, build and review the picks until they settle. Returns (candidate, local sha) pairs."""
    family = run.family
    target = run.target
    res = run.res
    work = run.work
    series = run.series
    limit = run.limit
    rng = run.rng
    check_build = run.check_build
    config = run.config
    chain = run.chain
    cfg = run.cfg
    lock = run.lock
    prof = run.prof
    vbase = run.vbase
    vtip = run.vtip
    queue = [c for c in res.by("picked") if not c.overlay and not c.kconfig]
    dtbs = [b["dtb"] for b in boards_of(family, target)]
    applied: list = []
    for attempt in range(1, ROUNDS + 1):
        with log.group(f"Cherry-pick {len(queue)} commits onto our series (attempt {attempt})"):
            applied = pick_all(queue, work, series, limit, family, target, mark=rng is None)
        if not applied:
            break
        excluded: dict[str, tuple[str, str]] = {}
        built: dict[str, list[str]] = {}
        if check_build and build.available():
            start = time.monotonic()
            with log.group(f"Build what the {len(applied)} backports touch"):
                per = {c.sha: build.targets_for(c.paths, work, config, chain, dtbs) for c, _ in applied}
                built = per
                targets = list(dict.fromkeys(t for ts in per.values() for t in ts))
                failed = build.build(work, targets)
                excluded = _blame(failed, applied, per, chain, work, series, res)
            res.build_seconds = time.monotonic() - start
        elif check_build:
            log.warn("cross compiler not found, skipping the build check", title="build check")
        if not excluded:
            picks_table(queue, applied, res)
            ailog.section("AI review", f"{cfg.model_for('review')} · {len(applied)} backports · effort {cfg.effort_for('review')}, "
                          f"flagged ones again at {cfg.review_escalate}")
            try:
                reviews, _ = review(applied, work, family, lock["KERNELBRANCH"], prof, built, cfg, REPO_ROOT / ".cache" / "ai",
                                    vendor_range=f"{vbase}..{vtip}", series=series)
            except Exception as e:  # the patches stay proposed without a review, the PR says so
                _problem(res, f"the AI review stopped: {log.redact(str(e))[:300]}")
                reviews = {}
            for c, _ in applied:
                rv = reviews.get(c.sha)
                if rv:
                    c.review = rv
                    if rv["verdict"] == "block":
                        excluded[c.sha] = ("maybe", f"review blocked it: {'; '.join(rv['notes']) or 'see the log'}")
        if not excluded:
            break
        for c in queue:
            if c.sha in excluded:
                c.status, c.reason = excluded[c.sha]
                log.warn(f"{c.sha[:12]} {c.subject}: {c.reason}", title=f"{family}/{target}")
        queue = [c for c in queue if c.sha not in excluded]
    else:  # still excluding after the last round: propose nothing rather than patches nobody built and reviewed together
        for c, _ in applied:
            c.status, c.reason, c.review = Status.UNSTABLE, f"still unstable after {ROUNDS} rounds of exclusions", {}
        _problem(res, f"the picks never settled after {ROUNDS} build and review rounds, nothing proposed")
        applied = []
    return applied


RELEASE = ("\n\n=== the release changes to the same files, from {old} to {new}: check that the patch still holds "
           "with them, also on error and teardown paths ===\n")
BUMP_REASON = ("Our own patch, {how} onto {new}. The release changes to the files it touches follow the diff. "
               "The bump is built by Verify, not in this check, so built is empty.")


def release_diff(work: Path, span: list[str], files: list[str]) -> str:
    """What the release changed in files, with whole functions when that fits."""
    for ctx in ("--function-context", "--unified=3"):
        diff = git("diff", ctx, span[0], span[1], "--", *files, cwd=work, check=False)
        lines = [l for l in diff.splitlines() if not l.startswith(("index ", "+++", "---"))]
        if len(lines) <= RELEASE_LINES:
            return "\n".join(lines)
    return "\n".join(lines[:RELEASE_LINES] + [f"... {len(lines) - RELEASE_LINES} more lines cut"])


def _review_bump(run: Run) -> None:
    """Our patches the bump refreshed or rebased get the same AI review as a backport, with the release changes
    to the files they touch, since a rebase can apply cleanly and still miss what the release changed around it."""
    b, cfg = (run.res.bump if run.res else None) or {}, run.cfg
    if not b.get("tip"):
        return
    try:
        if b.get("series") and b.get("span"):
            work = worktree(f"bump-{run.family}-{run.target}", b["tip"])
            b["removed"] = removed_uses(work, b["span"], b["series"], b["tip"])
        if b.get("commits") and cfg is not None:
            _review_bump_patches(run, b, cfg)
    except Exception as e:  # the bump stays proposed without a review, the status issue says why
        _problem(run.res, f"the checks of the bump stopped: {log.redact(str(e))[:300]}")


def _review_bump_patches(run: Run, b: dict, cfg) -> None:
    how = {f: "refreshed" for f in b["refresh"]} | {f: f"rebased ({r['how']})" for f, r in b["resolved"].items()}
    work = worktree(f"bump-{run.family}-{run.target}", b["tip"])  # a plan from the memo may come without its tree
    new = b["to"]
    applied, extra = [], {}
    for f in (f for f in how if f in b["commits"]):
        sha = b["commits"][f]
        touched = git("show", "--format=", "--name-only", sha, cwd=work).split()
        changes = release_diff(work, b["span"], touched)
        if not changes and f in b["refresh"]:  # the fuzz came from our other patches, the release left these files alone
            continue
        c = Candidate(sha=sha, subject=git("log", "-1", "--format=%s", sha, cwd=work).strip(), author="", paths=touched,
                      reason=BUMP_REASON.format(how=how[f], new=new), patch_file=f)
        extra[sha] = RELEASE.format(old=b["base"].partition(":")[2] or b["base"], new=new) + changes if changes else ""
        applied.append((c, sha))
    if cfg.bump_review_max and len(applied) > cfg.bump_review_max:
        run.res.notes.append(f"bump review: {len(applied) - cfg.bump_review_max} patches over the limit of "
                             f"{cfg.bump_review_max} not reviewed")
        applied = applied[:cfg.bump_review_max]
    if not applied:
        return
    ailog.section("AI review of the bump", f"{cfg.model_for('review')} · {len(applied)} of our patches on {new}")
    old = b["base"].partition(":")[2] or b["base"]
    span = (f"- {b['span'][0][:12]}..{b['span'][1][:12]}: the release we move to, {old} to {new}. `git log` and "
            "`git diff` on this range show what it changed, and HEAD has our series on the new base.")
    items, _ = review(applied, work, run.family, new, run.prof, {}, cfg, REPO_ROOT / ".cache" / "ai", extra=extra,
                      series=b["tip"], notes=span, release=f"{old}..{new}")
    name = {c.sha: c.patch_file for c, _ in applied}  # the schema wants a commit sha, the PR names the file
    b["review"] = {name[s]: {k: i[k] for k in ("verdict", "notes", "test") if k in i} for s, i in items.items() if s in name}
    if len(b["review"]) < len(applied):
        run.res.notes.append(f"bump review: {len(applied) - len(b['review'])} patches wait for the AI")


def _finish(run: Run) -> None:
    """Explain differing copies, name and export the picks, split them into pull requests and write the files."""
    family = run.family
    target = run.target
    res = run.res
    cfg = run.cfg
    tconf = run.tconf
    work = run.work
    series = run.series
    archive_dir = run.archive_dir
    lock = run.lock
    vbase = run.vbase
    vtip = run.vtip
    dry_run = run.dry_run
    source = run.source
    base_sha = run.base_sha
    fam = run.fam
    lock_updates = run.lock_updates
    overlay_data = run.overlay_data
    applied = run.picks
    archive = target_dir(family, target) / "archive"
    explain_differences(res, cfg, tconf, work, series, archive_dir, family, target, lock, f"{vbase}..{vtip}")
    _config_picks(res, work, family, target, dry_run)

    texts = _name_and_export(res, applied, work, archive, tconf, source, base_sha, family, target)
    applied = [(c, local) for c, local in applied if c.status == "picked"]
    _split(res, applied, texts, work, series, archive, base_sha, family, target, fam, cfg)
    for c in res.candidates:  # overlays are files, not patches: written as they are
        if c.overlay and c.status == "picked":
            src, name, theirs = c.follows.split(":")
            lock_updates.setdefault(src, {})[name] = theirs
            c.patch_file = ""
            if not dry_run:
                (REPO_ROOT / c.overlay).parent.mkdir(parents=True, exist_ok=True)
                (REPO_ROOT / c.overlay).write_text(overlay_data[c.sha])
            log.ok(f"overlay {Path(c.overlay).name}")
    with log.group(f"Write {len(applied)} patches" + (" (dry run)" if dry_run else "")):
        for c, _ in applied:
            if c.follows:
                src, name, theirs = c.follows.split(":")
                lock_updates.setdefault(src, {})[name] = theirs
            if not dry_run:
                (archive / c.patch_file).write_text(texts[c.sha])
            log.ok(c.patch_file)
        flock = filetree.load_lock(family)
        merged_lock = {k: {**flock.get(k, {}), **v} for k, v in lock_updates.items() if v}
        if merged_lock and any(flock.get(k) != v for k, v in merged_lock.items()) and not dry_run:
            path = filetree.save_lock(family, {**flock, **merged_lock})
            res.extra_files.append(str(path.relative_to(REPO_ROOT)))
            log.ok(f"{path.name} updated")


def track(family: str, target: str, dry_run: bool = True, limit: int = MAX_PER_RUN, check_build: bool = True) -> TrackResult:
    fam = load_family(family)
    tconf = fam["targets"][target]
    source = next((s for s in tconf["sources"] if s["kind"] in ("vendor-branch", "patch-dir")), None)
    lock = load_lock(family)["targets"][target]
    ensure_cache()
    if source is None:
        bumps = [s for s in tconf["sources"] if s["kind"] == "base-bump" and s.get("branch_pattern")]
        if not bumps:
            raise NoSource(f"{family}/{target} has no vendor-branch or patch-dir source to track")
        return vendor_base(family, target, bumps[0], lock)

    run = Run(family, target, fam, tconf, source, lock, dry_run, limit, check_build)
    _discover(run)
    res = TrackResult(family, target, source["id"], source["repo"], run.branch, run.vtip, lock["KERNELBRANCH"],
                      merges=[m[:12] for m in run.merges])
    for m in run.merges:
        log.warn(f"merge {m[:12]} in {run.branch}: changes made inside merges are not tracked", title=f"{family}/{target}")
    run.res = res
    _watch_versions(run)
    _build_series(run)
    _prepare_bump(run)
    _sort_candidates(run)
    _extra_sources(run)
    _mainline_fixes(run)
    _maintainer_decisions(run)
    _assess_candidates(run)
    run.picks = _pick_build_review(run)
    _review_bump(run)
    _finish(run)
    return res


ROUNDS = 6


def vendor_base(family: str, target: str, source: dict, lock: dict) -> TrackResult:
    """A vendor kernel target (radxa linux-7.0.N): nothing to backport, but a newer vendor branch is checked
    like a stable bump, so the status issue says what moving to it would drop or break."""
    branch, tip = newest_branch(source["repo"], source["branch_pattern"])
    ours = lock["KERNELBRANCH"].partition(":")[2]
    res = TrackResult(family, target, source["id"], source["repo"], branch, tip, lock["KERNELBRANCH"])
    res.notes += watch.vendor(source, ours)  # the vendor kernel stays on an older series on purpose
    if _version_key(branch) <= _version_key(ours):
        log.ok(f"{source['repo']} {branch} is the branch we use")
        return res
    with log.group(f"Apply our series on {branch}"):
        sha = fetch_base(source["repo"], f"branch:{branch}")
        wt = worktree(f"bump-{family}-{target}", sha)
        archive = target_dir(family, target) / "archive"
        applied = apply_series(family, target, wt, archive)
        drop, rebase = bump.classify(wt, archive, applied.failed)
        fuzz = sum(1 for t in applied.problems.values() if "needs_rebase" in t)
    text = (f"{source['id']} has {branch}, we use {ours}: {applied.applied - fuzz} of {applied.total} patches apply cleanly"
            + (f", {fuzz} with fuzz" if fuzz else "")
            + (f", {len(drop)} already there and can be dropped: {', '.join(drop)}" if drop else "")
            + (f", {len(rebase)} need a rebase: {', '.join(rebase)}" if rebase else ""))
    res.notes.append(text)
    log.info(text)
    return res


def _overlay_target(tdir: Path) -> str:
    """Where Armbian copies archive/overlay, from overlay-directories in the patching config."""
    cfg = tdir / "archive" / "0000.patching_config.yaml"
    data = yaml.safe_load(cfg.read_text()) if cfg.exists() else {}
    for d in (data or {}).get("overlay-directories", []):
        if d.get("source") == "overlay":
            return d["target"]
    return "arch/arm64/boot/dts/qcom/overlay"


def _problem(res: TrackResult, text: str) -> None:
    res.problems.append(text)
    log.warn(text, title=f"{res.family}/{res.target}")


def _blame(failed: dict[str, str], applied: list, per: dict, chain: set[str], work: Path, series: str,
           res: TrackResult) -> dict[str, tuple[str, str]]:
    """Which picks broke the build. A failure no pick explains is checked against the series alone."""
    if not failed:
        return {}
    commits = [c for c, _ in applied]
    out = {}
    for sha in build.culprits(failed, commits, chain):
        t = next((t for t in failed if t in per.get(sha, []) or t in ("prepare", "olddefconfig")), "")
        out[sha] = (Status.BUILD_FAILED, f"does not build on our base: {t}")
    if out:
        return out
    head = git("rev-parse", "HEAD", cwd=work)
    git("checkout", "-q", "--detach", "--force", series, cwd=work)
    alone = build.build(work, list(failed))
    git("checkout", "-q", "--detach", "--force", head, cwd=work)
    if alone:
        _problem(res, f"our series alone does not build {', '.join(sorted(alone))[:200]}, picks kept")
        return {}
    why = f"the build of {', '.join(sorted(failed))[:120]} fails with these picks and the cause is unclear"
    return {c.sha: (Status.BUILD_FAILED, why) for c in commits}


def _number_range(tconf: dict, source: dict) -> tuple[int, int] | None:
    r = tconf.get("numbering", {}).get(source["id"])
    return (int(r[0]), int(r[1])) if isinstance(r, list) and len(r) == 2 else None


def _numbers(archive: Path) -> set[int]:
    return {int(p.name[:4]) for p in archive.glob("[0-9][0-9][0-9][0-9]-*.patch")}


def _first_free(archive: Path, lo: int, hi: int, taken: set[int]) -> int | None:
    """Next number after the highest one used in [lo, hi], or None when the range is full."""
    inside = [n for n in _numbers(archive) | taken if lo <= n <= hi]
    n = (max(inside) + 1) if inside else lo
    return n if n <= hi else None


def _name_and_export(res: TrackResult, applied: list, work: Path, archive: Path, tconf: dict, source: dict,
                     base_sha: str, family: str, target: str) -> dict[str, str]:
    """Name each pick, export it, and check the archive still applies in the order Armbian uses (file names).

    Picks are tested on top of the whole series, but a number below our later patches makes Armbian apply them
    earlier. If the archive does not apply that way, the picks are renumbered after every numbered patch, and the
    ones that still break it are dropped.
    """
    if not applied:
        return {}
    repo = gitpython.Repo(work)
    texts = {c.sha: mbox_safe(export_commit_as_patch(repo, local)) for c, local in applied}
    mine = tconf.get("numbering", {}).get("mine", [700])[0]
    span = _number_range(tconf, source)

    def assign(late: bool) -> None:
        taken: set[int] = set()
        top = max([n for n in _numbers(archive) if n < 9000] or [0])
        syncs = max([n for n in _numbers(archive) if 9000 <= n < 10000] or [9000])
        for c, local in applied:
            if c.upstream_file:  # patch-dir sources keep their file names
                c.patch_file = c.upstream_file
                continue
            if c.follows:  # made on top of the whole series, so it sorts after every numbered patch
                syncs += 1
                n = syncs
            elif late:
                top += 1
                n = top
            else:
                n = (_first_free(archive, *span, taken) if span else None) or \
                    (max([x for x in _numbers(archive) | taken if x < mine] or [0]) + 1)
            taken.add(n)
            c.patch_file = _patch_name(work, n, local)

    late = False
    for _ in range(4):
        assign(late)
        live = [c for c, _ in applied if c.status == "picked"]
        if not live:
            break
        bad = _verify_order(family, target, base_sha, archive, {c.patch_file: texts[c.sha] for c in live})
        if not bad:
            break
        if not late and any(not c.upstream_file and not c.follows for c in live):
            log.info(f"{', '.join(sorted(bad))[:200]} do not apply in Armbian's order, numbering the picks after the series")
            late = True
            continue
        culprits = [c for c in live if c.patch_file in bad] or live
        for c in culprits:
            c.status, c.reason = Status.ORDER_FAILED, "does not apply in the order Armbian applies the patches"
            _problem(res, f"{c.patch_file}: {c.reason}")
    return texts


def _verify_order(family: str, target: str, base_sha: str, archive: Path, new: dict[str, str]) -> set[str]:
    """Apply the archive plus the new files on the base like Armbian does. Returns the files that fail."""
    with tempfile.TemporaryDirectory() as tmp:
        trial = Path(tmp) / "archive"
        shutil.copytree(archive, trial)
        for name, text in new.items():
            (trial / name).write_text(text)
        wt = worktree(f"verify-{family}-{target}", base_sha)
        try:
            result = apply_series(family, target, wt, trial)
        except Exception as e:  # a file the Armbian parser refuses fails on its own, not the whole run
            bad = [n for n in new if n in str(e)]
            if not bad:
                raise
            log.warn(f"{bad[0]}: {str(e)[:200]}")
            return set(bad)
    return {n.split(":")[0] for n in result.failed}


def explain_differences(res: TrackResult, cfg, tconf: dict, work: Path, series: str, archive_dir: Path, family: str,
                        target: str, lock: dict, vendor_range: str) -> None:
    """Task T8 for every file whose copy differs from upstream. Runs last, so it never takes budget from the picks."""
    differing = [c for c in res.candidates if c.status == "maybe" and c.url and not c.overlay
                 and (c.follows or (c.upstream_file and (archive_dir / c.upstream_file).exists()))]  # a new file has no copy yet
    if not (differing and cfg.mode == "ci" and cfg.api_key):
        return
    ailog.section("Why our copies differ", f"{cfg.model_for('compare')} · {len(differing)} files")
    ailog.call_header()
    ctx = {"work": work, "vendor_range": vendor_range, "series": series, "armbian_dir": f"patch/kernel/{lock['KERNELPATCHDIR']}"}

    def inputs(c: Candidate) -> tuple[str, str, list[str]]:
        if c.follows:  # a followed file: our tree after the series against the upstream file
            src, name, theirs_commit = c.follows.split(":")
            target_path = c.paths[0]
            ours_text = subprocess.run(["git", "show", f"{series}:{target_path}"], cwd=work, capture_output=True, text=True).stdout
            repo = next(s["repo"] for s in tconf["sources"] if s["id"] == src)
            theirs_text = filetree.content_at(repo, theirs_commit, c.url.split(f"/blob/{theirs_commit}/", 1)[-1])
            if theirs_text is None:
                raise RuntimeError(f"cannot read {name} at {theirs_commit[:12]} upstream")
            return name, compare.file_diff(ours_text, theirs_text), compare.patches_touching(work, series, target_path)
        ours_text = (archive_dir / c.upstream_file).read_text(errors="replace")  # a patch ROCKNIX changed after our copy
        theirs_text = subprocess.run(["git", "-C", str(KERNEL_GIT), "show", "--format=", c.sha], capture_output=True, text=True).stdout
        return c.upstream_file, compare.file_diff(patchdir.diff_body(ours_text), patchdir.diff_body(theirs_text)), [c.upstream_file]

    for i, c in enumerate(differing, 1):
        try:
            name, diff, ours_from = inputs(c)
            data = compare.explain(f"c{i}", name, diff, ours_from, c.url, family, ctx, cfg, REPO_ROOT / ".cache" / "ai")
            if data:
                c.compare = data
            elif compare.exhausted(cfg):  # budget used or the AI deferred: the rest waits for the next run
                log.info(f"{len(differing) - i} explanations wait for the next run")
                break
        except Exception as e:  # an explanation is a bonus, never a reason to stop
            log.warn(f"could not explain {c.upstream_file or c.subject}: {log.redact(str(e))[:300]}", title=f"{family}/{target}")
    ailog.flush_raw("Why our copies differ")


def save(res: TrackResult, path: Path) -> None:
    path.write_text(json.dumps({"schema": SCHEMA, **asdict(res), "candidates": [asdict(c) for c in res.candidates]}, indent=1))

