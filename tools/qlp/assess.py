"""AI assessment of candidate commits (task T6), batched and cached per commit."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from . import log
from .ai import harness
from .ai.config import AIConfig
from .ai.tasks import Task
from .gitops import KERNEL_GIT

BATCH = 10
ESCALATE_BATCH = 3
ESCALATE_TOKENS = 8000  # per commit: high effort used up to 7300 output tokens per commit on the first full run
MAX_DIFF_LINES = 80
MAX_MESSAGE_LINES = 20
TRAILER = re.compile(r"^(Signed-off-by|Reviewed-by|Acked-by|Tested-by|Cc|Link|Reported-by|Co-developed-by|Suggested-by):", re.I)


def excerpt(sha: str) -> tuple[str, str]:
    """Trimmed message (no trailers) and changed lines only, so a batch stays small."""
    msg = subprocess.run(["git", "-C", str(KERNEL_GIT), "show", "-s", "--format=%b", sha], capture_output=True, text=True).stdout
    body = [l for l in msg.splitlines() if l.strip() and not TRAILER.match(l)][:MAX_MESSAGE_LINES]
    diff = subprocess.run(["git", "-C", str(KERNEL_GIT), "show", "--format=", "--unified=0", sha], capture_output=True, text=True).stdout
    keep = [l for l in diff.splitlines() if l.startswith(("@@", "+", "-")) and not l.startswith(("+++", "---"))]
    cut = len(keep) > MAX_DIFF_LINES
    return "\n".join(body), "\n".join(keep[:MAX_DIFF_LINES]) + (f"\n... {len(keep) - MAX_DIFF_LINES} more lines" if cut else "")


STYLE = {"take": "bold green", "skip": "dim", "maybe": "yellow"}


def show_decision(item: dict, subject: str) -> None:
    style = STYLE.get(item["decision"], "")
    log.console.print(
        f"  [{style}]{item['decision']:<5}[/] {item['sha'][:12]} {subject[:60]}\n"
        f"        [cyan]{item['hardware']}[/] | {item['kind']} | risk {item['risk']} | confidence {item['confidence']}"
        + (f" | needs {', '.join(d[:12] for d in item['depends_on'])}" if item.get("depends_on") else "")
        + f"\n        {item['reason']}", highlight=False)


def report(cands: list, answers: dict[str, dict]) -> None:
    from .report import Report

    r = Report("AI assessment", ["Commit", "Subject", "Decision", "Hardware", "Kind", "Risk", "Confidence", "Reason"])
    for c in cands:
        a = answers.get(c.sha)
        if a:
            r.add(c.sha[:12], c.subject[:50], a["decision"], a["hardware"][:40], a["kind"], a["risk"], a["confidence"], a["reason"][:90])
    if r.rows:
        r.print()


def _cache_path(state: Path, cfg: AIConfig, sha: str) -> Path:
    return state / "assess" / f"{cfg.model_for('triage')}-{cfg.thinking_for('triage')}-{cfg.effort_for('triage')}-{cfg.prompt_version}" / f"{sha}.json"


def _ask(n: str, batch: list, commits: list, family: str, base: str, profile: str, cfg: AIConfig, state: Path,
         effort: str | None = None):
    """One batch. Returns the items, "split" when the reply was cut at the output limit, or None to stop the run."""
    task = Task("T6", prompt_version=cfg.prompt_version, id=f"assess-{family}-{batch[0].sha[:12]}-{len(batch)}", meta={"shas": [c.sha for c in batch], "effort": effort,
        "max_tokens": ESCALATE_TOKENS * len(batch) if effort else None}, fields={
        "FAMILY": family, "BASE": base, "PROFILE": profile, "COMMITS_JSON": json.dumps(commits, indent=1)})
    res = harness.run(task, cfg, state)
    used = res.usage
    log.info(f"batch {n}: {len(batch)} commits, {res.status}, {res.calls} call(s) to {res.model or cfg.model_for('triage')} "
             f"in {res.seconds:.0f} s, tokens {used.get('input', 0)} in ({used.get('cached', 0)} cached) / {used.get('output', 0)} out"
             + (" (from cache)" if res.cached else ""))
    for e in res.notes + res.errors:
        log.warn(f"batch {n}: {e}", title="assessment")
    if res.prompt or res.raw:
        with log.group(f"AI batch {n}: prompt and raw reply"):
            log.console.print(f"[dim]system prompt: {res.system_chars} chars (static, cacheable)[/]")
            log.console.print("[bold]user message[/]")
            log.console.print(res.prompt, markup=False, highlight=False)
            log.console.print("[bold]reply[/]")
            log.console.print(res.raw, markup=False, highlight=False)
    if res.status == "deferred":
        log.warn(f"AI deferred: {res.errors[0] if res.errors else 'quota'}, the rest waits for the next run", title="assessment")
        return None
    if res.truncated and not res.data:
        return "split"
    if res.status != "ok" or not res.data:
        log.warn(f"batch {n} rejected: {'; '.join(res.errors) or res.status}", title="assessment")
        return []
    return res.data["items"]


def _run_batches(todo: list, out: dict, family: str, base: str, profile: str, cfg: AIConfig, state: Path,
                 effort: str | None, size: int, tag: str) -> None:
    # Batches are filled up to 70% of the prompt limit or `size` commits, whichever comes first.
    budget = int(cfg.max_prompt_kb * 1024 * 0.7)
    batches: list[tuple[list, list]] = []
    cur, cur_json, used = [], [], 0
    for c in todo:
        message, diff = excerpt(c.sha)
        item = {"sha": c.sha, "subject": c.subject, "author": c.author, "message": message,
                "files": c.paths[:30], "evidence": c.reason, "diff": diff}
        n = len(json.dumps(item))
        if cur and (len(cur) >= size or used + n > budget):
            batches.append((cur, cur_json))
            cur, cur_json, used = [], [], 0
        cur.append(c)
        cur_json.append(item)
        used += n
    if cur:
        batches.append((cur, cur_json))
    log.info(f"{len(batches)} batches at effort {effort or cfg.effort_for('triage')}")
    queue = [(f"{tag}{i + 1}", b, c) for i, (b, c) in enumerate(batches)]
    failures = 0
    while queue:
        n, batch, commits = queue.pop(0)
        res = _ask(n, batch, commits, family, base, profile, cfg, state, effort)
        if res is None:
            break
        failures = failures + 1 if res == [] else 0
        if failures >= 2:
            log.error("two batches in a row were rejected, stopping the assessment to save quota", title="assessment")
            break
        if res == "split":
            if len(batch) == 1:
                log.warn(f"batch {n}: one commit still overflows the output limit, it waits", title="assessment")
                continue
            half = len(batch) // 2
            log.warn(f"batch {n}: reply cut at the output limit, splitting it in two", title="assessment")
            queue[:0] = [(f"{n}a", batch[:half], commits[:half]), (f"{n}b", batch[half:], commits[half:])]
            continue
        subjects = {c.sha: c.subject for c in batch}
        answered = {item["sha"] for item in res}
        missing = [i for i, c in enumerate(batch) if c.sha not in answered]
        if missing and res and not n.endswith("r"):
            queue.append((f"{n}r", [batch[i] for i in missing], [commits[i] for i in missing]))
        for item in res:
            if effort:
                item["escalated"] = True
            show_decision(item, subjects.get(item["sha"], ""))
            out[item["sha"]] = item
            p = _cache_path(state, cfg, item["sha"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(item))


def assess(cands: list, family: str, base: str, profile: str, cfg: AIConfig, state: Path) -> dict[str, dict]:
    """Return sha -> assessment. Commits without an answer (AI off, quota, errors) are simply missing."""
    out: dict[str, dict] = {}
    todo = []
    for c in cands:
        p = _cache_path(state, cfg, c.sha)
        # An answer from any model with the same reasoning mode and prompt version is reused.
        pattern = f"*-{cfg.thinking_for('triage')}-{cfg.effort_for('triage')}-{cfg.prompt_version}/{c.sha}.json"
        hits = [p] if p.exists() else sorted((state / "assess").glob(pattern))
        if hits:
            out[c.sha] = json.loads(hits[0].read_text())
        else:
            todo.append(c)
    log.info(f"{len(out)} assessments from cache, {len(todo)} to ask")
    if cfg.mode != "ci" or not cfg.api_key:
        if todo:
            log.warn(f"AI assessment unavailable (mode {cfg.mode}, key {'set' if cfg.api_key else 'missing'}), "
                     f"{len(todo)} commits wait", title="assessment")
        return out
    _run_batches(todo, out, family, base, profile, cfg, state, effort=None, size=BATCH, tag="")
    # Second pass: commits the quick pass could not settle are asked again with more reasoning.
    hard = [c for c in cands if c.sha in out and not out[c.sha].get("escalated")
            and (out[c.sha]["decision"] == "maybe" or out[c.sha]["confidence"] == "low")]
    if hard and cfg.triage_escalate != "off":
        log.info(f"{len(hard)} commits were unclear, asking again at effort {cfg.triage_escalate}")
        _run_batches(hard, out, family, base, profile, cfg, state, effort=cfg.triage_escalate, size=ESCALATE_BATCH, tag="h")
    return out
