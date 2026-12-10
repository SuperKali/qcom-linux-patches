"""Known cases the assessment must decide right, run on demand with qlp ai-eval to catch regressions.

evals/<family>.yaml names a repository commit (at) and commits with the decision expected there. The cases run on
that commit's archive with the current qlp code, through the filters and then the AI with an empty memo.
"""

from __future__ import annotations

import datetime as dt
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

from rich.markup import escape

from . import ailog, log
from .layout import REPO_ROOT

EVALS = REPO_ROOT / "evals"


def load(family: str) -> dict:
    path = EVALS / f"{family}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"no cases for {family}: evals/{path.name}")
    data = yaml.safe_load(path.read_text()) or {}
    for c in data.get("cases", []):
        if c.get("expect") not in ("take", "skip"):
            raise ValueError(f"{path.name}: {c.get('sha', '?')} expects take or skip, not {c.get('expect')!r}")
    return data


def tree_at(at: str) -> Path:
    """This repository at commit at, with the current tools/ copied over it."""
    from .gitops import CACHE

    tree = CACHE / "eval" / at[:12]
    if (tree / ".git").exists():
        subprocess.run(["git", "checkout", "-q", "--detach", "--force", at], cwd=tree, check=True)
    else:
        tree.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "worktree", "prune"], cwd=REPO_ROOT, check=True)
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(tree), at], cwd=REPO_ROOT, check=True)
    shutil.rmtree(tree / "tools")
    shutil.copytree(REPO_ROOT / "tools", tree / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(REPO_ROOT / "ai.yaml", tree / "ai.yaml")  # the settings under test, the archive stays historical
    return tree


def run_at(family: str, data: dict, only: list[str]) -> int:
    """Run the cases in a checkout of data['at'], sharing the kernel cache."""
    from .gitops import CACHE

    tree = tree_at(data["at"])
    log.info(f"cases run on the archive at {data['at'][:12]}, with the qlp code of this checkout")
    argv = [sys.executable, "-m", "qlp.cli", "ai-eval", "--family", family, "--here", *(x for s in only for x in ("--only", s))]
    env = {**os.environ, "PYTHONPATH": str(tree / "tools"), "QLP_CACHE": str(CACHE), "QLP_EVAL_CASES": str(EVALS / f"{family}.yaml")}
    return subprocess.run(argv, cwd=tree, env=env).returncode


def evaluate(family: str, data: dict, only: list[str]) -> int:
    """Filters, then the AI with an empty memo, on this checkout. Returns the number of wrong decisions."""
    from . import evidence, track
    from .ai.agent import Toolbox, web_tools
    from .ai.config import load_config
    from .assess import assess
    from .gitops import CACHE, KERNEL_GIT, git
    from .importer import load_lock
    from .layout import load_family

    target = data.get("target", "edge")
    cases = [c for c in data["cases"] if not only or any(c["sha"].startswith(s) for s in only)]
    fam = load_family(family)
    tconf = fam["targets"][target]
    source = next(s for s in tconf["sources"] if s["kind"] in ("vendor-branch", "patch-dir"))
    lock = load_lock(family)["targets"][target]
    track.ensure_cache()
    run = track.Run(family, target, fam, tconf, source, lock, True, 0, False)
    track._discover(run)
    track._build_series(run)
    from .ai import sandbox
    if sandbox.isolated() and "fatal" in sandbox.run("git rev-parse HEAD", run.work):
        log.error(f"{sandbox.ai_user()} cannot read {run.work}: give it x on every parent directory, "
                  f"for example setfacl -m u:{sandbox.ai_user()}:x <dir>")
        return len(cases)
    cfg = load_config()
    prof = track.profile(family, target, lock["KERNELBRANCH"], run.chain, source.get("paths", []), run.work)

    rows, cands = {}, []
    for case in cases:
        sha = git("-C", str(KERNEL_GIT), "rev-parse", "--verify", "--quiet", f"{case['sha']}^{{commit}}", check=False)
        if not sha:
            rows[case["sha"]] = (case, "-", "missing", "commit not in the fetched branch")
            continue
        c = track.commit_info(sha)
        case.setdefault("subject", c.subject)
        msg = git("-C", str(KERNEL_GIT), "show", "-s", "--format=%B", sha)
        ev = evidence.collect(c.paths, msg, run.work, run.config, run.chain, run.ours["subjects"], track.norm_subject)
        c.evidence = ev.summary()
        verdict, c.reason = ev.verdict()
        rows[case["sha"]] = (case, verdict, "", c.reason)
        if verdict == "assess":
            cands.append((case, c))

    state = CACHE / "ai-eval" / dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")  # empty memo, every case is asked

    def tools():
        return Toolbox(run.work, f"{run.vbase}..{run.vtip}", web_tools(cfg), cfg.web_calls_per_run, series=run.series,
                       armbian_dir=f"patch/kernel/{lock['KERNELPATCHDIR']}")

    answers = assess([c for _, c in cands], family, lock["KERNELBRANCH"], prof, cfg, state,
                     tools=tools if cfg.review_tools and cfg.api == "anthropic" else None, paths=source.get("paths", [])) \
        if cands else {}
    for case, c in cands:
        a = answers.get(c.sha)
        rows[case["sha"]] = (case, "assess", a["decision"] if a else "no answer", a["reason"] if a else "")

    wrong = 0
    table = []
    for case, verdict, decision, why in rows.values():
        got = "skip" if verdict == "skip" else decision
        ok = got == case["expect"]
        wrong += not ok
        table.append([case["sha"][:12], escape(case.get("subject", "")[:60]), case["expect"],
                      f"filter {verdict}" if verdict != "assess" else "AI", escape(got), "[green]ok[/]" if ok else "[red]wrong[/]",
                      escape(why[:140])])
    ailog.table([("commit", {}), ("subject", {}), ("expect", {}), ("by", {}), ("got", {}), ("", {}), ("why", {})], table)
    log.console.print(f"{len(rows) - wrong} of {len(rows)} right" + (f", answers in {state}" if cands else ""))
    return wrong


def main(family: str, here: bool, only: list[str]) -> int:
    data = load(family) if not here else yaml.safe_load(Path(os.environ["QLP_EVAL_CASES"]).read_text())
    if data.get("at") and not here:
        return run_at(family, data, only)
    return 1 if evaluate(family, data, only) else 0
