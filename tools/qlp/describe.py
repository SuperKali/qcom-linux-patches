"""Title and description of each pull request (task T4), with a plain fallback when the AI is not there.

One call per group, cached by the commits it holds, so a group that does not change costs nothing the next night.
A reply that fails the prose lint is dropped and the fallback is used.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from . import ailog, log
from .ai import harness
from .ai.config import AIConfig
from .ai.tasks import Task
from .groups import Group, prefix

MAX_MESSAGE = 1500
MAX_COMMITS = 12
MAX_CALLS = 40   # descriptions also count in the run budget, this keeps them from taking all of it


TRAILER = re.compile(r"^[A-Za-z-]+: \S")
MAX_PARAGRAPH = 450
MIN_TEXT = 200
LIST = re.compile(r"^(\d+[.)]|[-*]) ")


def paragraph(message: str) -> str:
    """Opening prose of a commit message body, unwrapped: the upstream author's own words.

    Paragraphs are joined until the text says something (MIN_TEXT). Indented logs and code are left out together
    with the sentence ending in a colon that introduces them, a colon that introduces a list ends the text, and the
    result is cut at a sentence end."""
    body = message.split("\n", 1)[1] if "\n" in message else ""
    blocks = [b for b in body.strip().split("\n\n") if b.strip()]
    text = ""
    for i, block in enumerate(blocks):
        lines = block.splitlines()
        if lines[0].startswith((" ", "\t")):
            continue
        prose = [l.strip() for l in lines if l.strip()]
        if all(TRAILER.match(l) or l.startswith("(cherry picked") for l in prose):
            break
        if text and LIST.match(prose[0]):
            break
        part = " ".join(prose)
        if part.endswith(":"):
            nxt = blocks[i + 1] if i + 1 < len(blocks) else ""
            if nxt.startswith((" ", "\t")):  # introduces a log or code: drop that sentence
                part = part[: part.rfind(". ") + 1] if ". " in part else ""
            else:  # introduces a list: the sentence is the summary
                text = f"{text} {part[:-1]}.".strip()
                break
        text = f"{text} {part}".strip()
        if len(text) >= MIN_TEXT:
            break
    if len(text) > MAX_PARAGRAPH:
        cut = text[:MAX_PARAGRAPH].rsplit(". ", 1)[0]
        text = cut + "." if len(cut) > 80 else text[:MAX_PARAGRAPH].rsplit(" ", 1)[0] + " ..."
    return text


def fallback(g: Group, picks: list, messages: dict[str, str] | None = None) -> None:
    """Without the AI: the subject of a single commit or the common prefix of a set, and the first paragraph the
    upstream author wrote. The assessment notes are terse and stay out of the pull request."""
    first = picks[0]
    if g.key == "config":  # the commit subject says defconfig, the pull request changes kernel.config
        opts = [f"CONFIG_{k}" for c in picks for k in c.kconfig]
        g.title = f"kernel.config: enable {', '.join(opts[:3])}" + (f" and {len(opts) - 3} more" if len(opts) > 3 else "")
    elif len(picks) == 1:
        g.title = first.subject
    elif g.key == "sync":
        g.title = f"sync {len(picks)} files with upstream"
    else:
        common = prefix(first.subject) if all(prefix(c.subject) == prefix(first.subject) for c in picks) else ""
        g.title = f"{common}: {len(picks)} patches from one series" if common else f"{first.subject} and {len(picks) - 1} more"
    messages = messages or {}
    g.text = next((paragraph(messages[c.sha]) for c in picks if paragraph(messages.get(c.sha, ""))), "")
    tests = [c.review.get("test") for c in picks if c.review and c.review.get("test")]
    g.test = tests[0] if tests else ""
    risks = [(c.ai or {}).get("risk") for c in picks]
    g.risk = next((r for r in ("high", "medium", "low") if r in risks), "")
    g.described_by = "rules"


def _message(c, work: Path) -> str:
    if c.overlay or c.upstream_file or c.follows or c.kconfig:
        return ""
    return subprocess.run(["git", "log", "-1", "--format=%B", c.sha], cwd=work, capture_output=True, text=True).stdout


def _commit(c, work: Path) -> dict:
    if c.kconfig:  # only the options we set matter, the rest of the defconfig commit is already in our config
        return {"subject": c.subject, "set_in_our_kernel_config": [f"CONFIG_{k}={v}" for k, v in c.kconfig.items()],
                "why_we_take_it": c.reason, "hardware": (c.ai or {}).get("hardware", "")}
    msg = subprocess.run(["git", "log", "-1", "--format=%B", c.sha], cwd=work, capture_output=True, text=True).stdout
    stat = subprocess.run(["git", "show", "--format=", "--stat=100", c.sha], cwd=work, capture_output=True, text=True).stdout
    return {"subject": c.subject, "message": msg[:MAX_MESSAGE], "stat": stat.strip().splitlines()[-12:],
            "why_we_take_it": c.reason, "hardware": (c.ai or {}).get("hardware", ""),
            "review": (c.review or {}).get("notes", []), "fixes_our_patch": c.fixes}


def describe(groups: list[Group], by_sha: dict, family: str, boards: str, work: Path, cfg: AIConfig, state: Path) -> None:
    messages = {s: _message(by_sha[s], work) for g in groups for s in g.shas}
    for g in groups:
        fallback(g, [by_sha[s] for s in g.shas], messages)
    if not (cfg.summaries and cfg.mode == "ci" and cfg.api_key) or not groups:
        return
    ailog.section("Pull request descriptions", f"{cfg.model_for('summary')} · {len(groups)} groups")
    ailog.call_header()
    spent = 0
    for n, g in enumerate(groups, 1):
        if spent >= MAX_CALLS:
            log.info(f"{MAX_CALLS} description calls used, the other pull requests keep the plain description")
            break
        picks = [by_sha[s] for s in g.shas]
        commits = [_commit(c, work) if not (c.overlay or c.upstream_file) else
                   {"subject": c.subject, "why_we_take_it": c.reason, "file": c.upstream_file or Path(c.overlay).name}
                   for c in picks[:MAX_COMMITS]]
        task = Task("T4", prompt_version=cfg.prompt_version, id=f"describe-{family}-{g.id}",
                    fields={"FAMILY": family, "BOARDS": boards, "COMMITS_JSON": json.dumps(commits, indent=1)},
                    meta={"effort": cfg.effort_for("summary"), "max_tokens": cfg.max_output_tokens.get("summary", 6000)})
        try:
            res = harness.run(task, cfg, state)
        except Exception as e:  # a description is never a reason to stop the run
            log.warn(f"could not describe {g.id}: {log.redact(str(e))[:200]}")
            continue
        spent += 0 if res.cached else max(res.calls, 1)
        ailog.call("describe", f"d{n}", len(picks), res, "")
        if res.status == "deferred":
            log.info("AI deferred, the other pull requests keep the plain description")
            break
        if res.status != "ok" or not res.data:
            continue
        d = res.data
        if g.key != "config":
            g.title = picks[0].subject if len(picks) == 1 else d["title"].strip()
        g.text, g.test, g.risk = d["text"].strip(), d["test"].strip() or g.test, d["risk"]
        g.described_by = "ai"
