"""Explain why our copy of a followed file differs from upstream (task T8), with lookups in our tree and armbian/build."""

from __future__ import annotations

import difflib
import json
import subprocess
from pathlib import Path

from . import ailog
from .ai import harness
from .ai.agent import Toolbox, web_tools
from .ai.config import AIConfig
from .ai.tasks import Task

MAX_DIFF_LINES = 600
STYLE = {"keep-ours": "green", "take-theirs": "yellow", "merge-both": "cyan", "unsure": "red"}


def file_diff(ours: str, theirs: str) -> str:
    lines = list(difflib.unified_diff(ours.splitlines(), theirs.splitlines(), "ours", "upstream", lineterm="", n=3))
    extra = len(lines) - MAX_DIFF_LINES
    return "\n".join(lines[:MAX_DIFF_LINES]) + (f"\n... {extra} more lines" if extra > 0 else "")


def patches_touching(work: Path, series: str, path: str) -> list[str]:
    """Our patch files that changed path, in apply order (the series has one commit per patch)."""
    out = subprocess.run(["git", "log", "--reverse", "--format=%s", series, "--", path], cwd=work, capture_output=True, text=True).stdout
    return [s.removeprefix("patch: ") for s in out.splitlines() if s.startswith("patch: ")]


def explain(n: str, name: str, diff: str, ours_from: list[str], url: str, family: str, ctx: dict, cfg: AIConfig, state: Path) -> dict | None:
    fields = {"FAMILY": family, "FILE_JSON": json.dumps({"name": name, "diff": diff, "ours_from": ours_from, "upstream": url}, indent=1)}
    task = Task("T8", prompt_version=cfg.prompt_version, id=f"compare-{family}-{name}", fields=fields,
                meta={"effort": cfg.effort_for("compare"), "max_tokens": cfg.max_output_tokens.get("compare", 16000)})
    tools = Toolbox(ctx["work"], ctx["vendor_range"], web_tools(cfg), cfg.web_calls_per_run, ctx["series"], ctx["armbian_dir"]) \
        if cfg.api == "anthropic" else None
    res = harness.run(task, cfg, state, tools=tools)
    note = ""
    if res.status == "ok" and res.data:
        counts = {v: sum(1 for i in res.data["items"] if i["verdict"] == v) for v in STYLE}
        note = "  ".join(f"[{STYLE[v]}]{k} {v}[/]" for v, k in counts.items() if k)
        if res.tool_log:
            note += f"  [dim]{ailog.plural(len(res.tool_log), 'lookup')}[/]"
    ailog.call("compare:1", n, 1, res, note)
    return res.data if res.status == "ok" else None
