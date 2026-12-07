"""AI review of the backports that applied and built (task T7), cached by patch content.

Two passes: every patch at the review effort, then the ones flagged concern or block one by one at
review_escalate. A second look that fails keeps the first verdict.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from . import ailog, log
from .ai import harness
from .ai.config import AIConfig
from .ai.tasks import Task

BATCH = 3
TOKENS = 8000        # per patch, reasoning included: 8 patches at effort max overflowed 16000 on the first full run
MIN_TOKENS = 16000
SECOND_TOKENS = 24000
MAX_DIFF_LINES = 150
STYLE = {"ok": "green", "concern": "yellow", "block": "bold red"}


def changed_lines(work: Path, local: str) -> str:
    diff = subprocess.run(["git", "show", "--format=", "--unified=0", local], cwd=work, capture_output=True, text=True).stdout
    keep = [l for l in diff.splitlines() if l.startswith(("diff --git", "@@", "+", "-")) and not l.startswith(("+++", "---"))]
    extra = len(keep) - MAX_DIFF_LINES
    return "\n".join(keep[:MAX_DIFF_LINES]) + (f"\n... {extra} more lines" if extra > 0 else "")


def _cache(state: Path, cfg: AIConfig, effort: str, subject: str, diff: str) -> Path:
    key = hashlib.sha256(f"{cfg.model_for('review')}\0{cfg.thinking_for('review')}\0{effort}\0{cfg.prompt_version}\0{subject}\0{diff}".encode()).hexdigest()
    return state / "review" / f"{key}.json"


def _flagged(item: dict) -> bool:
    return item["verdict"] in ("concern", "block")


def _ask(n: str, key: str, batch: list, family: str, base: str, profile: str, built: dict[str, list[str]], cfg: AIConfig,
         state: Path, effort: str, max_tokens: int):
    """batch: (candidate, diff, cache path). Logs one line and returns the outcome."""
    patches = [{"sha": c.sha, "subject": c.subject, "hardware": (c.ai or {}).get("hardware", ""),
                "reason": c.reason, "built": built.get(c.sha, []), "diff": diff} for c, diff, _ in batch]
    task = Task("T7", prompt_version=cfg.prompt_version, id=f"review-{family}-{batch[0][0].sha[:12]}-{len(batch)}",
                meta={"shas": [c.sha for c, _, _ in batch], "effort": effort, "max_tokens": max_tokens},
                fields={"FAMILY": family, "BASE": base, "PROFILE": profile, "PATCHES_JSON": json.dumps(patches, indent=1)})
    res = harness.run(task, cfg, state)
    note = ""
    if res.status == "ok" and res.data:
        counts = {v: sum(1 for i in res.data["items"] if i["verdict"] == v) for v in STYLE}
        note = "  ".join(f"[{STYLE[v]}]{k} {v}[/]" for v, k in counts.items() if k)
    elif res.truncated and not res.data:
        note = f"[magenta]split {len(batch) // 2} + {len(batch) - len(batch) // 2}[/]" if len(batch) > 1 else "[red]no answer[/]"
    ailog.call(key, n, len(batch), res, note)
    return res


def _run(todo: list, out: dict, missed: set, summaries: list, ctx: tuple, effort: str, size: int, tag: str, key: str,
         budget) -> set[str]:
    """Returns the shas left out because the AI deferred (quota), which are worth asking again."""
    family, base, profile, built, cfg, state = ctx
    ailog.call_header()
    queue = [(f"{tag}{i // size + 1}", todo[i:i + size]) for i in range(0, len(todo), size)]
    failures = 0
    while queue:
        n, batch = queue.pop(0)
        res = _ask(n, key, batch, family, base, profile, built, cfg, state, effort, budget(len(batch)))
        if res.status == "deferred":
            log.warn("AI deferred, the remaining patches are not reviewed in this run", title="review")
            later = {c.sha for c, _, _ in batch} | {c.sha for _, b in queue for c, _, _ in b}
            missed.update(later)
            return later
        if res.truncated and not res.data:
            if len(batch) > 1:
                half = len(batch) // 2
                queue[:0] = [(f"{n}a", batch[:half]), (f"{n}b", batch[half:])]
            else:
                missed.add(batch[0][0].sha)
            continue
        failures = failures + 1 if res.status != "ok" or not res.data else 0
        if failures:
            missed.update(c.sha for c, _, _ in batch)
            if failures >= 2:
                log.error("two review batches in a row were rejected, stopping the review to save quota", title="review")
                missed.update(c.sha for _, b in queue for c, _, _ in b)
                break
            continue
        if tag == "r":
            summaries.append(res.data["summary"])
        paths = {c.sha: p for c, _, p in batch}
        for item in res.data["items"]:
            if tag != "r":
                item["escalated"] = True
            out[item["sha"]] = item
            paths[item["sha"]].parent.mkdir(parents=True, exist_ok=True)
            paths[item["sha"]].write_text(json.dumps(item))
    return set()


def review(applied: list, work: Path, family: str, base: str, profile: str, built: dict[str, list[str]], cfg: AIConfig,
           state: Path) -> tuple[dict[str, dict], str]:
    """applied: (candidate, local sha) pairs. Returns sha -> review item, plus the overall summary."""
    first, second = cfg.effort_for("review"), cfg.review_escalate
    out: dict[str, dict] = {}
    summaries: list[str] = []
    todo, again = [], []
    for c, local in applied:
        diff = changed_lines(work, local)
        p1, p2 = _cache(state, cfg, first, c.subject, diff), _cache(state, cfg, second, c.subject, diff)
        if second != "off" and p2.exists():
            out[c.sha] = json.loads(p2.read_text())
        elif p1.exists():
            out[c.sha] = json.loads(p1.read_text())
            if second != "off" and _flagged(out[c.sha]):
                again.append((c, diff, p2))
        else:
            todo.append((c, diff, p1))
    log.info(f"{len(out)} reviews from cache, {len(todo)} to ask")
    if (todo or again) and (cfg.mode != "ci" or not cfg.api_key):
        log.warn(f"AI review unavailable (mode {cfg.mode}), {len(todo)} patches not reviewed", title="review")
        return out, ""
    ctx = (family, base, profile, built, cfg, state)
    missed: set[str] = set()
    if todo:
        ailog.heading("pass 1", f"{ailog.plural(len(todo), 'patch')}, effort {first}, {BATCH} per call")
        _run(todo, out, missed, summaries, ctx, first, BATCH, "r", "review:1", lambda n: max(MIN_TOKENS, TOKENS * n))
        ailog.flush_raw("AI review pass 1")
        again += [(c, diff, _cache(state, cfg, second, c.subject, diff)) for c, diff, _ in todo
                  if second != "off" and c.sha in out and _flagged(out[c.sha])]
    if again:
        ailog.heading("pass 2", f"{ailog.plural(len(again), 'flagged patch')}, effort {second}, one per call")
        kept: set[str] = set()
        later = _run(again, out, kept, summaries, ctx, second, 1, "m", "review:2", lambda n: SECOND_TOKENS)
        ailog.flush_raw("AI review pass 2")
        for c, _, p2 in again:
            if c.sha in kept - later and c.sha in out:  # no answer at this effort: keep the first verdict, do not ask every run
                p2.parent.mkdir(parents=True, exist_ok=True)
                p2.write_text(json.dumps({**out[c.sha], "second_look": "no answer"}))
        if kept - later:
            log.info(f"{len(kept - later)} second looks gave no answer, their first verdict stays")
    rows = []
    for c, _ in applied:
        item = out.get(c.sha)
        if not item:
            if c.sha in missed:
                rows.append(("[red]not reviewed[/]", c.sha, c.subject, "no usable reply"))
        elif _flagged(item):
            rows.append((f"[{STYLE[item['verdict']]}]{item['verdict']}[/]", c.sha, c.subject, "; ".join(item["notes"]) or "-"))
    good = sum(1 for c, _ in applied if out.get(c.sha, {}).get("verdict") == "ok")
    if good:
        rows.append(("[green]ok[/]", "", f"[green]{ailog.plural(good, 'patch')}[/]", ""))
    ailog.verdicts("verdicts", rows)
    return out, " ".join(summaries)
