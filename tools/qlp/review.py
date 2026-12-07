"""AI review of the backports that applied and built (task T7), cached by patch content."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from . import log
from .ai import harness
from .ai.config import AIConfig
from .ai.tasks import Task

BATCH = 3
TOKENS = 8000      # per patch, reasoning included: 8 patches at effort max overflowed 16000 on the first full run
MIN_TOKENS = 16000
MAX_DIFF_LINES = 150
STYLE = {"ok": "green", "concern": "yellow", "block": "bold red"}


def changed_lines(work: Path, local: str) -> str:
    diff = subprocess.run(["git", "show", "--format=", "--unified=0", local], cwd=work, capture_output=True, text=True).stdout
    keep = [l for l in diff.splitlines() if l.startswith(("diff --git", "@@", "+", "-")) and not l.startswith(("+++", "---"))]
    extra = len(keep) - MAX_DIFF_LINES
    return "\n".join(keep[:MAX_DIFF_LINES]) + (f"\n... {extra} more lines" if extra > 0 else "")


def _ask(n: str, batch: list, family: str, base: str, profile: str, built: dict[str, list[str]], cfg: AIConfig, state: Path):
    patches = [{"sha": c.sha, "subject": c.subject, "hardware": (c.ai or {}).get("hardware", ""),
                "reason": c.reason, "built": built.get(c.sha, []), "diff": diff} for c, diff, _ in batch]
    task = Task("T7", prompt_version=cfg.prompt_version, id=f"review-{family}-{batch[0][0].sha[:12]}-{len(batch)}",
                meta={"shas": [c.sha for c, _, _ in batch], "max_tokens": max(MIN_TOKENS, TOKENS * len(batch))},
                fields={"FAMILY": family, "BASE": base, "PROFILE": profile, "PATCHES_JSON": json.dumps(patches, indent=1)})
    res = harness.run(task, cfg, state)
    used = res.usage
    log.info(f"review batch {n}: {len(batch)} patches, {res.status}, {res.calls} call(s) to {res.model or cfg.model_for('review')} in {res.seconds:.0f} s, "
             f"tokens {used.get('input', 0)} in ({used.get('cached', 0)} cached) / {used.get('output', 0)} out")
    for e in res.notes + res.errors:
        log.warn(f"review batch {n}: {e}", title="review")
    if res.prompt or res.raw:
        with log.group(f"AI review batch {n}: prompt and raw reply"):
            log.console.print("[bold]user message[/]")
            log.console.print(res.prompt, markup=False, highlight=False)
            log.console.print("[bold]reply[/]")
            log.console.print(res.raw, markup=False, highlight=False)
    return res


def review(applied: list, work: Path, family: str, base: str, profile: str, built: dict[str, list[str]], cfg: AIConfig,
           state: Path) -> tuple[dict[str, dict], str]:
    """applied: (candidate, local sha) pairs. Returns sha -> review item, plus the overall summary."""
    out: dict[str, dict] = {}
    summaries: list[str] = []
    todo = []
    for c, local in applied:
        diff = changed_lines(work, local)
        key = hashlib.sha256(f"{cfg.model_for('review')}\0{cfg.thinking_for('review')}\0{cfg.effort_for('review')}\0{cfg.prompt_version}\0{c.subject}\0{diff}".encode()).hexdigest()
        path = state / "review" / f"{key}.json"
        if path.exists():
            out[c.sha] = json.loads(path.read_text())
        else:
            todo.append((c, diff, path))
    log.info(f"{len(out)} reviews from cache, {len(todo)} to ask")
    if todo and (cfg.mode != "ci" or not cfg.api_key):
        log.warn(f"AI review unavailable (mode {cfg.mode}), {len(todo)} patches not reviewed", title="review")
        return out, ""
    queue = [(str(i // BATCH + 1), todo[i:i + BATCH]) for i in range(0, len(todo), BATCH)]
    failures = 0
    while queue:
        n, batch = queue.pop(0)
        res = _ask(n, batch, family, base, profile, built, cfg, state)
        if res.status == "deferred":
            log.warn("AI deferred, the remaining patches are not reviewed in this run", title="review")
            break
        if res.truncated and not res.data:
            if len(batch) == 1:
                log.warn(f"review batch {n}: one patch still overflows the output limit, it waits", title="review")
                continue
            half = len(batch) // 2
            log.warn(f"review batch {n}: reply cut at the output limit, splitting it in two", title="review")
            queue[:0] = [(f"{n}a", batch[:half]), (f"{n}b", batch[half:])]
            continue
        failures = failures + 1 if res.status != "ok" or not res.data else 0
        if failures >= 2:
            log.error("two review batches in a row were rejected, stopping the review to save quota", title="review")
            break
        if failures:
            continue
        summaries.append(res.data["summary"])
        subjects = {c.sha: c.subject for c, _, _ in batch}
        paths = {c.sha: p for c, _, p in batch}
        for item in res.data["items"]:
            style = STYLE.get(item["verdict"], "")
            log.console.print(f"  [{style}]{item['verdict']:<7}[/] {item['sha'][:12]} {subjects.get(item['sha'], '')[:60]}"
                              + "".join(f"\n          {n_}" for n_ in item["notes"]) + f"\n          test: {item['test']}",
                              highlight=False)
            out[item["sha"]] = item
            paths[item["sha"]].parent.mkdir(parents=True, exist_ok=True)
            paths[item["sha"]].write_text(json.dumps(item))
    return out, " ".join(summaries)
