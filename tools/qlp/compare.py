"""Explain why our copy of a followed file differs from upstream (task T8), with lookups in our tree and armbian/build.

The comparisons have their own call budget per run (compare_max_calls) and fewer lookup turns (compare_tool_turns).
After the first deferred call (quota, rate limit, run time, budget) DEFERRED is set and explain returns None at once.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import subprocess
from pathlib import Path

from . import ailog, log
from .ai import harness
from .ai.agent import Toolbox, web_tools
from .ai.config import AIConfig
from .ai.tasks import Task

MAX_DIFF_LINES = 600
MAX_TOOLS_PER_TURN = 3
STYLE = {"keep-ours": "green", "take-theirs": "yellow", "merge-both": "cyan", "unsure": "red"}
DEFERRED = False  # set when a comparison deferred: the rest of this run is skipped, check it after explain returns None
_CALLS = [0]      # calls spent on comparisons in this run


def reset() -> None:
    """Start a new run: clear the deferred flag and the call count."""
    global DEFERRED
    DEFERRED = False
    _CALLS[0] = 0


def file_diff(ours: str, theirs: str) -> str:
    lines = list(difflib.unified_diff(ours.splitlines(), theirs.splitlines(), "ours", "upstream", lineterm="", n=3))
    extra = len(lines) - MAX_DIFF_LINES
    return "\n".join(lines[:MAX_DIFF_LINES]) + (f"\n... {extra} more lines" if extra > 0 else "")


def patches_touching(work: Path, series: str, path: str) -> list[str]:
    """Our patch files that changed path, in apply order (the series has one commit per patch)."""
    out = subprocess.run(["git", "log", "--reverse", "--format=%s", series, "--", path], cwd=work, capture_output=True, text=True).stdout
    return [s.removeprefix("patch: ") for s in out.splitlines() if s.startswith("patch: ")]


def explain(n: str, name: str, diff: str, ours_from: list[str], url: str, family: str, ctx: dict, cfg: AIConfig, state: Path) -> dict | None:
    """The model's answer, or None. None with DEFERRED set means the AI deferred and later files are not asked."""
    global DEFERRED
    if DEFERRED:
        return None
    left = cfg.compare_max_calls - _CALLS[0]
    if left <= 0:
        DEFERRED = True
        log.warn(f"compare budget of {cfg.compare_max_calls} calls used, the other files wait for the next run", title="compare")
        return None
    fields = {"FAMILY": family, "FILE_JSON": json.dumps({"name": name, "diff": diff, "ours_from": ours_from, "upstream": url}, indent=1)}
    # the URL carries the upstream HEAD commit, which moves on every push: the key uses the content only
    key = {"FAMILY": family, "name": name, "diff": hashlib.sha256(diff.encode()).hexdigest(), "ours_from": ours_from}
    task = Task("T8", prompt_version=cfg.prompt_version, id=f"compare-{family}-{name}", fields=fields,
                meta={"effort": cfg.effort_for("compare"), "max_tokens": cfg.max_output_tokens.get("compare", 16000),
                      "key_fields": key, "max_turns": cfg.compare_tool_turns, "max_calls": left,
                      "max_tools_per_turn": MAX_TOOLS_PER_TURN})
    tools = Toolbox(ctx["work"], ctx["vendor_range"], web_tools(cfg), cfg.web_calls_per_run, ctx["series"], ctx["armbian_dir"]) \
        if cfg.api == "anthropic" else None
    res = harness.run(task, cfg, state, tools=tools)
    _CALLS[0] += res.calls
    note = ""
    if res.status == "ok" and res.data:
        counts = {v: sum(1 for i in res.data["items"] if i["verdict"] == v) for v in STYLE}
        note = "  ".join(f"[{STYLE[v]}]{k} {v}[/]" for v, k in counts.items() if k)
        if res.tool_log:
            note += f"  [dim]{ailog.plural(len(res.tool_log), 'lookup')}[/]"
    ailog.call("compare:1", n, 1, res, note)
    if res.status == "deferred":
        DEFERRED = True
        log.warn(f"AI deferred: {res.errors[0] if res.errors else 'quota'}, the other files wait for the next run", title="compare")
    return res.data if res.status == "ok" else None
