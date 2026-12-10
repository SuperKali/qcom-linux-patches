"""Task T9: an independent pass that keeps only the review notes it can prove, with their cause."""

from __future__ import annotations

import json
from pathlib import Path

from . import ailog
from .ai import harness, pool
from .ai.agent import Toolbox, web_tools
from .ai.config import AIConfig
from .ai.tasks import Task

CAUSE = {"release": "release", "patch": "patch", "preexisting": "already there", "unknown": "cause unknown"}


def _ask(n: str, sha: str, subject: str, diff: str, item: dict, family: str, base: str, release: str, profile: str,
         cfg: AIConfig, state: Path, tools: Toolbox | None):
    task = Task("T9", prompt_version=cfg.prompt_version, id=f"verify-{family}-{sha[:12]}",
                meta={"effort": cfg.effort_for("verify") if cfg.effort_for("verify") != "default" else cfg.review_escalate,
                      "max_tokens": cfg.max_output_tokens.get("verify", 16000)},
                fields={"FAMILY": family, "BASE": base, "RELEASE": release or "none, this is a backport onto our tree",
                        "PROFILE": profile, "PATCH_JSON": json.dumps({"sha": sha, "subject": subject, "verdict": item["verdict"],
                                                                     "notes": item["notes"], "diff": diff}, indent=1)})
    res = harness.run(task, cfg, state, tools=tools)
    note = ""
    if res.status == "ok" and res.data:
        kept = sum(1 for v in res.data["notes"] if v["verdict"] == "confirmed")
        note = f"[green]{kept} held[/]  [dim]{len(res.data['notes']) - kept} dropped[/]"
    ailog.call("verify", n, 1, res, note)
    return res


def apply(item: dict, answer: dict) -> dict:
    """The item with only proven notes, ok when none is left. Notes without an answer stay."""
    answers = answer["notes"][:len(item["notes"])]
    kept = [v for v in answers if v["verdict"] == "confirmed"]
    dropped = [v for v in answers if v["verdict"] != "confirmed"]
    unchecked = item["notes"][len(answers):]
    out = {**item, "notes": [f"{v['note']} ({CAUSE.get(v['cause'], v['cause'])})" for v in kept] + unchecked,
           "dropped": [f"{v['note']}: {v['evidence']}" for v in dropped], "verified": True}
    if not out["notes"]:
        out["verdict"] = "ok"
    return out


def check(out: dict[str, dict], diffs: dict[str, tuple[str, str]], ctx: tuple, release: str = "") -> None:
    """Verify the flagged items of out in place, diffs: sha -> (subject, diff)."""
    family, base, profile, _built, cfg, state, work, vrange, series, notes = ctx
    if not cfg.verify or cfg.mode != "ci" or not cfg.api_key:
        return
    todo = [s for s, i in out.items() if i["verdict"] in ("concern", "block") and not i.get("verified") and s in diffs]
    if not todo:
        return
    ailog.heading("verify", f"{ailog.plural(len(todo), 'flagged patch')}, a fresh look tries to disprove each note")
    ailog.call_header()

    def job(j):
        n, sha = j
        tools = Toolbox(work, vrange, web_tools(cfg), cfg.web_calls_per_run, series=series, notes=notes) \
            if cfg.review_tools and cfg.api == "anthropic" else None
        subject, diff = diffs[sha]
        res = _ask(n, sha, subject, diff, out[sha], family, base, release, profile, cfg, state, tools)
        return res.data if res.status == "ok" and res.data else None

    jobs = [(f"v{i + 1}", s) for i, s in enumerate(todo)]
    for (_, sha), answer in zip(jobs, pool.run_all(jobs, job, cfg.parallel)):
        if answer:
            out[sha] = apply(out[sha], answer)
    ailog.flush_raw("AI verification")
