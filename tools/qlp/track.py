"""Track a vendor branch and backport what our series is missing.

Stateless by design: every run starts from main, so the rolling pull request is rebuilt from scratch
and only changes when the result changes. Patches the maintainer does not want go in decisions/<family>.yaml.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import re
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
from .review import review
from .apply import apply_series, ordered_patch_files
from . import compare, filetree, patchdir
from .gitops import KERNEL_GIT, ensure_cache, fetch_base, git, worktree
from .layout import REPO_ROOT, load_family, target_dir

sys.path.insert(0, str(Path(__file__).parent / "vendor_armbian"))
from common.patching_utils import export_commit_as_patch  # noqa: E402

MAX_PER_RUN = 40
IDENTITY = {"GIT_AUTHOR_NAME": "SuperKali", "GIT_AUTHOR_EMAIL": "hello@superkali.me",
            "GIT_COMMITTER_NAME": "SuperKali", "GIT_COMMITTER_EMAIL": "hello@superkali.me"}
SUBJECT_PREFIX = re.compile(r"^(\[[^\]]*\]\s*|(FROMLIST|FROMGIT|UPSTREAM|BACKPORT|PENDING|ANDROID|WIP)\s*:\s*)+", re.I)
CHERRY = re.compile(r"\(cherry picked from commit ([0-9a-f]{12,40})\)")
VERSION = re.compile(r"(\d+)")


@dataclass
class Candidate:
    sha: str
    subject: str
    author: str
    paths: list[str]
    patch_id: str = ""
    status: str = ""       # carried | ignored | skipped | assess | picked | maybe | pending | conflict
    reason: str = ""
    evidence: str = ""
    ai: dict = field(default_factory=dict)
    review: dict = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    patch_file: str = ""
    url: str = ""            # link to the patch upstream when the sha is local (patch-dir sources)
    upstream_file: str = ""  # file name kept from a patch-dir source
    follows: str = ""        # "<source>:<file>:<upstream commit>" for a file-tree sync
    compare: dict = field(default_factory=dict)  # why our copy differs from upstream (T8)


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
    review_summary: str = ""
    build_seconds: float = 0.0
    extra_files: list[str] = field(default_factory=list)  # repo files the PR carries besides the patches

    def by(self, status: str) -> list[Candidate]:
        return [c for c in self.candidates if c.status == status]


def norm_subject(subject: str) -> str:
    return " ".join(SUBJECT_PREFIX.sub("", subject).lower().split())


def _version_key(name: str) -> tuple[int, ...]:
    return tuple(int(x) for x in VERSION.findall(name))


def newest_branch(repo: str, pattern: str) -> tuple[str, str]:
    out = subprocess.run(["git", "ls-remote", "--heads", repo], capture_output=True, text=True, check=True, timeout=120).stdout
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
        for m in re.finditer(r"^Subject: (.+)$", text, re.M):
            keys["subjects"].add(norm_subject(m.group(1)))
        keys["shas"] |= {s[:12] for s in CHERRY.findall(text)}
        pid = _patch_id(text)
        if pid:
            keys["patch_ids"].add(pid)
    return keys


def load_decisions(family: str) -> list[dict]:
    path = REPO_ROOT / "decisions" / f"{family}.yaml"
    if not path.exists():
        return []
    return (yaml.safe_load(path.read_text()) or {}).get("ignore", [])


def _ignored(c: Candidate, target: str, rules: list[dict]) -> str | None:
    for r in rules:
        if r.get("target") and r["target"] != target:
            continue
        if r.get("sha") and c.sha.startswith(r["sha"]):
            return r.get("reason", "ignored")
        if r.get("subject") and norm_subject(r["subject"]) == norm_subject(c.subject):
            return r.get("reason", "ignored")
    return None


def board_dt(family: str, work: Path) -> tuple[set[str], set[str]]:
    """Compatible strings and the device tree files of our boards (dts plus every included dtsi)."""
    compats: set[str] = set()
    seen: set[Path] = set()

    def scan(path: Path) -> None:
        if path in seen or not path.exists():
            return
        seen.add(path)
        text = path.read_text(errors="replace")
        compats.update(relevance.dts_compatibles(text))
        for inc in re.findall(r'#include\s+"([^"]+\.dtsi)"', text):
            scan(path.parent / inc)

    for board in load_family(family).get("boards", []):
        scan(work / "arch/arm64/boot/dts" / board["dtb"].replace(".dtb", ".dts"))
    for dtso in (target_dir(family, "edge") / "archive" / "overlay").glob("*.dtso"):
        compats.update(relevance.dts_compatibles(dtso.read_text(errors="replace")))
    return compats, {str(p.relative_to(work)) for p in seen}


def full_config(family: str, target: str, work: Path) -> dict[str, str]:
    """Our kernel.config expanded with olddefconfig, so symbols on by default are visible."""
    (work / ".config").write_text((target_dir(family, target) / "kernel.config").read_text())
    r = subprocess.run(["make", "-s", "ARCH=arm64", "olddefconfig"], cwd=work, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"olddefconfig failed: {r.stderr.strip()[-300:]}")
    return evidence.load_config(work / ".config")


def profile(family: str, target: str, base: str, chain: set[str], paths: list[str], work: Path | None = None) -> str:
    """What the AI knows about the boards: curated components, enabled device tree nodes, kernel, usual paths."""
    from .hwprofile import board_profile

    fam = load_family(family)
    lines = [f"kernel: {target} branch on {base}"]
    lines += [board_profile(family, b, work) for b in fam.get("boards", [])]
    lines.append(f"usual paths for this family: {', '.join(paths)}")
    return "\n".join(lines)


def _next_number(archive: Path, limit: int) -> int:
    nums = [int(p.name[:4]) for p in archive.glob("[0-9][0-9][0-9][0-9]-*.patch") if int(p.name[:4]) < limit]
    return (max(nums) if nums else 0) + 1


def _patch_name(work: Path, number: int, commit: str = "HEAD") -> str:
    with tempfile.TemporaryDirectory() as tmp:
        out = git("format-patch", "-1", f"--start-number={number}", "-o", tmp, commit, cwd=work)
        return Path(out.splitlines()[-1]).name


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
            c.status, c.reason = "conflict", f"waits for {', '.join(w[:12] for w in waits)} (same files)"
            c.conflicts = [p for p in c.paths if p in blocked]
            blocked.update({p: c.sha for p in c.paths})
            continue
        if len(applied) >= limit:
            c.status, c.reason = "pending", f"over the {limit} patch limit for one run"
            continue
        x = ["-x"] if mark and not c.url and not c.follows else []  # local shas mean nothing to readers
        r = subprocess.run(["git", "-c", "merge.conflictStyle=zdiff3", "cherry-pick", *x, "-s", c.sha],
                           cwd=work, capture_output=True, text=True, env=env)
        if r.returncode != 0:
            status = git("status", "--porcelain", cwd=work)
            conflicts = [l[3:] for l in status.splitlines() if l[:2] in ("UU", "AA", "DU", "UD", "AU", "UA")]
            subprocess.run(["git", "cherry-pick", "--abort"], cwd=work, capture_output=True)
            if not conflicts and ("empty" in r.stdout + r.stderr or "nothing to commit" in r.stdout + r.stderr):
                c.status, c.reason = "carried", "already in our tree"
                continue
            c.status, c.conflicts = "conflict", conflicts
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
        if c.status == "conflict":
            waits = c.reason.startswith("waits")
            rows.append(["[dim]waits[/]" if waits else "[yellow]conflict[/]", c.sha[:12], escape(c.subject),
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
             f"[green]{len(res.by('picked')) + len(res.by('conflict'))} take[/]  [yellow]{len(res.by('maybe'))} maybe[/]  "
             f"[dim]{len(res.by('skipped'))} skip[/]"],
            ["cherry-pick", "", "", ailog.duration(res.build_seconds) if res.build_seconds else "",
             f"[green]{sum(1 for c in res.candidates if c.patch_file)} applied[/]  [yellow]{len(res.by('conflict'))} conflict or waiting[/]  "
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
    log.console.print(f"AI calls in the last {cfg.window_hours} hours [bold]{budget.in_window()}[/] of {cfg.max_calls_per_window}")
    plain = [[re.sub(r"\[/?[^\]]*\]", "", cell) for cell in row] for row in rows]
    ailog.step_summary("### " + f"{res.family}/{res.target} against {res.branch}\n\n| step | calls | tokens out | time | result |\n"
                       "|:--|--:|--:|--:|:--|\n" + "\n".join("| " + " | ".join(r) + " |" for r in plain) + "\n")


def track(family: str, target: str, dry_run: bool = True, limit: int = MAX_PER_RUN, check_build: bool = True) -> TrackResult:
    fam = load_family(family)
    tconf = fam["targets"][target]
    source = next(s for s in tconf["sources"] if s["kind"] in ("vendor-branch", "patch-dir"))
    rng = None
    lock = yaml.safe_load((REPO_ROOT / "families" / family / "armbian.lock.yaml").read_text())["targets"][target]
    ensure_cache()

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

    res = TrackResult(family, target, source["id"], source["repo"], branch, vtip, lock["KERNELBRANCH"],
                      merges=[m[:12] for m in merges])
    for m in merges:
        log.warn(f"merge {m[:12]} in {branch}: changes made inside merges are not tracked", title=f"{family}/{target}")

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
        if applied.failed:
            raise RuntimeError(f"our series does not apply: {', '.join(applied.failed)}")
        git("add", "-A", cwd=work)
        subprocess.run(["git", "commit", "-q", "--no-verify", "--allow-empty", "-m", f"{family}/{target} series"], cwd=work,
                       check=True, env={**os.environ, **IDENTITY})
        series = git("rev-parse", "HEAD", cwd=work)
        log.ok(f"{applied.applied} patches applied on {base_sha[:12]}, series commit {series[:12]}")
        ours = our_series(family, target)
        compats, chain = board_dt(family, work)
        config = full_config(family, target, work)
        log.info(f"{len(ours['subjects'])} subjects, {len(ours['shas'])} cherry-picked shas, {len(compats)} board compatibles, "
                 f"{len(chain)} DT files, {sum(1 for v in config.values() if v in ('y', 'm'))} config symbols on")

    rules = load_decisions(family)
    archive_dir = target_dir(family, target) / "archive"
    with log.group("Sort the candidates"):
        if rng:  # a patch that does not apply on the release ROCKNIX targets is listed, not proposed
            for name, why in rng.failed.items():
                if not (archive_dir / name).exists():
                    res.candidates.append(Candidate(sha=hashlib.sha1(name.encode()).hexdigest(), subject=name, author="",
                                                    paths=[], status="conflict", upstream_file=name,
                                                    reason=f"does not apply on {rng.release} with the shared patches: {why}"))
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

    lock_updates: dict[str, dict] = {}
    for ft in [s for s in tconf["sources"] if s["kind"] == "file-tree"]:
        if not ft.get("target") or not ft.get("ref"):  # overlay folders are copied, not patched into the tree
            log.info(f"{ft['id']}: overlay tracking is not implemented yet, skipped")
            continue
        try:
            with log.group(f"Follow the {ft['id']} files"):
                changes, records = filetree.follow(ft, family, work, series, {**os.environ, **IDENTITY})
        except Exception as e:  # an extra source must never stop the backports
            log.warn(f"{ft['id']} could not be followed this run: {log.redact(str(e))[:300]}", title=f"{family}/{target}")
            git("checkout", "-q", "--detach", series, cwd=work)
            continue
        lock_updates.setdefault(ft["id"], {}).update(records)
        for ch in changes:
            c = Candidate(sha=ch["sha"] or filetree.synthetic_sha(ch["name"]), author=ft["id"], paths=[ch["target"]],
                          subject=f"arm64: dts: qcom: {Path(ch['name']).stem}: sync with {ft['id']}",
                          status=ch["status"], reason=ch["reason"], url=ch["url"], follows=f"{ft['id']}:{ch['name']}:{ch['theirs']}")
            res.candidates.append(c)

    cfg = ai_config()
    differing = [c for c in res.candidates if c.status == "maybe" and c.url]
    if differing and cfg.mode == "ci" and cfg.api_key:
        ailog.section("Why our copies differ", f"{cfg.model_for('compare')} · {len(differing)} files")
        ailog.call_header()
        ctx = {"work": work, "vendor_range": f"{vbase}..{vtip}", "series": series,
               "armbian_dir": f"patch/kernel/{lock['KERNELPATCHDIR']}"}
        def inputs(c: Candidate) -> tuple[str, str, list[str]]:
            if c.follows:  # a followed file: our tree after the series against the upstream file
                src, name, theirs_commit = c.follows.split(":")
                target_path = c.paths[0]
                ours_text = subprocess.run(["git", "show", f"{series}:{target_path}"], cwd=work, capture_output=True, text=True).stdout
                repo = next(s["repo"] for s in tconf["sources"] if s["id"] == src)
                theirs_text = filetree.content_at(repo, theirs_commit, c.url.split(f"/blob/{theirs_commit}/", 1)[-1]) or ""
                return name, compare.file_diff(ours_text, theirs_text), compare.patches_touching(work, series, target_path)
            ours_text = (archive_dir / c.upstream_file).read_text(errors="replace")  # a patch ROCKNIX changed after our copy
            theirs_text = subprocess.run(["git", "-C", str(KERNEL_GIT), "show", "--format=", c.sha],
                                         capture_output=True, text=True).stdout
            return c.upstream_file, compare.file_diff(patchdir.diff_body(ours_text), patchdir.diff_body(theirs_text)), \
                [c.upstream_file]

        for i, c in enumerate(differing, 1):
            try:
                name, diff, ours_from = inputs(c)
                data = compare.explain(f"c{i}", name, diff, ours_from, c.url, family, ctx, cfg, REPO_ROOT / ".cache" / "ai")
                if data:
                    c.compare = data
            except Exception as e:  # an explanation is a bonus, never a reason to stop
                log.warn(f"could not explain {c.upstream_file or c.subject}: {log.redact(str(e))[:300]}", title=f"{family}/{target}")
        ailog.flush_raw("Why our copies differ")

    prof = profile(family, target, lock["KERNELBRANCH"], chain, source.get("paths", []), work)
    ailog.section("AI assessment", f"{cfg.model_for('triage')} · {len(res.by('assess'))} commits the filters could not decide")
    titles = ", ".join(b.get("title", b["dtb"]) for b in fam.get("boards", []))
    log.console.print(f"[dim]board profile:[/] {titles} · {sum(1 for l in prof.splitlines() if l.startswith('  - '))} components · "
                      f"{len(prof.splitlines())} lines, sent with every call")
    with log.group("Board profile sent to the AI"):
        log.console.print(prof, markup=False, highlight=False)
    answers = assess(res.by("assess"), family, lock["KERNELBRANCH"], prof, cfg, REPO_ROOT / ".cache" / "ai")
    needed = {d for a in answers.values() if a["decision"] == "take" for d in a.get("depends_on", [])}
    for c in res.by("assess"):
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

    archive = target_dir(family, target) / "archive"
    queue = res.by("picked")
    dtbs = [b["dtb"] for b in fam.get("boards", [])]
    applied: list = []
    for attempt in range(1, 4):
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
                for sha in build.culprits(failed, [c for c, _ in applied], chain):
                    t = next((t for t in failed if t in per.get(sha, []) or t in ("prepare", "olddefconfig")), "")
                    excluded[sha] = ("conflict", f"does not build on our base: {t}")
            res.build_seconds = time.monotonic() - start
        elif check_build:
            log.warn("cross compiler not found, skipping the build check", title="build check")
        if not excluded:
            picks_table(queue, applied, res)
            ailog.section("AI review", f"{cfg.model_for('review')} · {len(applied)} backports · effort {cfg.effort_for('review')}, "
                          f"flagged ones again at {cfg.review_escalate}")
            reviews, rsum = review(applied, work, family, lock["KERNELBRANCH"], prof, built, cfg, REPO_ROOT / ".cache" / "ai",
                                   vendor_range=f"{vbase}..{vtip}")
            res.review_summary = rsum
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

    number = _next_number(archive, tconf.get("numbering", {}).get("mine", [700])[0])
    syncs = _next_number(archive, 10000) if any(c.follows for c, _ in applied) else 0
    syncs = max(syncs, 9001)  # file syncs are made on top of the whole series, so they sort after every patch
    with log.group(f"Write {len(applied)} patches" + (" (dry run)" if dry_run else "")):
        for c, local in applied:
            if c.upstream_file:  # patch-dir sources keep their file names
                c.patch_file = c.upstream_file
            elif c.follows:
                c.patch_file, syncs = _patch_name(work, syncs, local), syncs + 1
                src, name, theirs = c.follows.split(":")
                lock_updates.setdefault(src, {})[name] = theirs
            else:
                c.patch_file, number = _patch_name(work, number, local), number + 1
            if not dry_run:
                (archive / c.patch_file).write_text(export_commit_as_patch(gitpython.Repo(work), local))
            log.ok(c.patch_file)
        flock = filetree.load_lock(family)
        merged_lock = {k: {**flock.get(k, {}), **v} for k, v in lock_updates.items() if v}
        if merged_lock and any(flock.get(k) != v for k, v in merged_lock.items()) and not dry_run:
            path = filetree.save_lock(family, {**flock, **merged_lock})
            res.extra_files.append(str(path.relative_to(REPO_ROOT)))
            log.ok(f"{path.name} updated")
    return res


def save(res: TrackResult, path: Path) -> None:
    path.write_text(json.dumps({**asdict(res), "candidates": [asdict(c) for c in res.candidates]}, indent=1))

