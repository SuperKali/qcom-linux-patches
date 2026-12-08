"""Run one AI task: cache, budget, single call, parse, deterministic checks."""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .. import prose
from . import providers
from .config import AIConfig
from .guards import GuardReport, check_resolution
from .tasks import RESOLVE, Task, parse_reply, render


@dataclass
class Outcome:
    status: str  # resolved | needs_prereq | needs_context | obsolete | cannot_resolve | ok | needs_human | deferred
    data: dict | None = None
    errors: list[str] = field(default_factory=list)
    report: GuardReport | None = None
    usage: dict = field(default_factory=dict)
    calls: int = 0
    cached: bool = False
    seconds: float = 0.0
    prompt: str = ""        # last user message sent, for the log
    system_chars: int = 0
    raw: str = ""           # last raw reply, for the log
    model: str = ""         # model that answered
    notes: list[str] = field(default_factory=list)  # kept even when the call succeeds, e.g. a model fallback
    truncated: bool = False  # the last reply hit the output token limit
    reasoning: str = ""      # last thinking text, for the calls file
    tool_log: list[str] = field(default_factory=list)  # lookups the model made in our tree and upstream


_LOCK = threading.Lock()
_RUN_CALLS = 0  # calls made by this process, shared by every Budget
_STARTED = dt.datetime.now(dt.timezone.utc)


class Budget:
    """Counts calls per run and in a rolling window that matches the provider quota (5 hours on the Z.ai Coding Plan).
    The log lives in the bot state, one JSON line per call, one file per month."""

    def __init__(self, cfg: AIConfig, log: Path):
        self.cfg, self.log = cfg, log

    @property
    def run_calls(self) -> int:
        return _RUN_CALLS

    def in_window(self) -> int:
        now = dt.datetime.now(dt.timezone.utc)
        since = (now - dt.timedelta(hours=self.cfg.window_hours)).isoformat(timespec="seconds")
        prev = self.log.with_name(f"{(now.replace(day=1) - dt.timedelta(days=1)):%Y-%m}.jsonl")
        n = 0
        for f in {prev, self.log}:
            if f.exists():
                for line in f.read_text().splitlines():
                    m = re.search(r'"at": "([^"]+)"', line)
                    if m and m.group(1) >= since:
                        c = re.search(r'"calls": (\d+)', line)
                        n += int(c.group(1)) if c else 1
        return n

    def allow(self, extra: int = 0) -> str | None:
        """extra: calls already made by a multi-turn task that are not recorded yet."""
        if self.cfg.run_hours and dt.datetime.now(dt.timezone.utc) - _STARTED > dt.timedelta(hours=self.cfg.run_hours):
            return f"run time of {self.cfg.run_hours} hours used, the rest waits so the AI window does not reach the day"
        if self.run_calls + extra >= self.cfg.max_calls_per_run:
            return f"run budget of {self.cfg.max_calls_per_run} calls used"
        if self.in_window() + extra >= self.cfg.max_calls_per_window:
            return f"budget of {self.cfg.max_calls_per_window} calls in {self.cfg.window_hours} hours used"
        return None

    def record(self, task: Task, reply: providers.Reply) -> None:
        global _RUN_CALLS
        n = getattr(reply, "calls", 1) or 1
        entry = {"day": dt.date.today().isoformat(), "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "task": task.id, "type": task.type, "model": reply.model,
                 **reply.usage, "seconds": reply.duration_s, "calls": n}
        with _LOCK:
            _RUN_CALLS += n
            self.log.parent.mkdir(parents=True, exist_ok=True)
            with self.log.open("a") as f:
                f.write(json.dumps(entry) + "\n")


def _post_check(task: Task, data: dict, out: Outcome) -> None:
    if task.type in RESOLVE:
        out.report = check_resolution(task.files, data, task.allowed_write, task.meta.get("upstream_patch", ""))
        if data["status"] != "resolved":
            out.status = data["status"]
        else:
            out.status = "resolved" if out.report.passed else "needs_human"
        return
    out.status = "ok"
    if task.type == "T4":
        for line in data["lines"]:
            issues = prose.lint(line["text"])
            if issues:
                out.errors.append(f"summary for {line['sha'][:12]} dropped: {issues[0]}")
                line["text"] = ""
    if task.type in ("T4", "T6", "T7"):
        expected = task.meta.get("shas")
        if expected is None:
            return
        key = "lines" if task.type == "T4" else "items"
        data[key], unknown, missing = match_shas(data[key], list(expected))
        if unknown:
            out.notes.append(f"ignored {len(unknown)} item(s) for commits not in the batch")
        if missing:
            out.notes.append(f"no answer for {len(missing)} commit(s), they are asked again")
        if not data[key]:
            out.status = "needs_human"
            out.errors.append("reply has no item for any commit in the batch")


def match_shas(items: list[dict], expected: list[str]) -> tuple[list[dict], list[str], list[str]]:
    """Put items in input order, accepting a unique sha prefix of 7+ chars. Returns items, unknown, missing."""
    by_sha: dict[str, dict] = {}
    unknown = []
    for item in items:
        got = str(item.get("sha", "")).strip().lower()
        hits = [e for e in expected if len(got) >= 7 and e.startswith(got)] if got not in expected else [got]
        if len(hits) != 1 or hits[0] in by_sha:
            unknown.append(got)
            continue
        item["sha"] = hits[0]
        by_sha[hits[0]] = item
    return [by_sha[e] for e in expected if e in by_sha], unknown, [e for e in expected if e not in by_sha]

def run(task: Task, cfg: AIConfig, state_dir: Path, call=providers.complete, tools=None) -> Outcome:
    """tools: an agent.Toolbox to let the model look things up, one provider call per turn."""
    if cfg.mode == "off":
        return Outcome("needs_human", errors=["AI is off (ai.yaml mode: off)"])
    model = cfg.model_for(task.schema_name)
    thinking = cfg.thinking_for(task.schema_name)
    effort = task.meta.get("effort") or cfg.effort_for(task.schema_name)
    cache = state_dir / "cache" / f"{task.cache_key(model + ':' + thinking + ':' + effort)}.json"
    if cache.exists():
        saved = json.loads(cache.read_text())
        out = Outcome(saved["status"], data=saved["data"], errors=saved["errors"], cached=True)
        if out.data:
            _post_check(task, out.data, out)
        return out

    budget = Budget(cfg, state_dir / "usage" / f"{dt.date.today():%Y-%m}.jsonl")
    contexts = [cfg.context_lines] + ([cfg.context_lines_retry] if task.type in RESOLVE and task.files else [])
    out, data, parse_retry = Outcome("needs_human"), None, True
    i = 0
    while i < len(contexts):
        task.context_lines = contexts[i]
        prompt = render(task)
        size_kb = len(prompt.user.encode()) // 1024
        if size_kb > cfg.max_prompt_kb:
            out.errors.append(f"prompt is {size_kb} KB, over the {cfg.max_prompt_kb} KB limit, resolve by hand")
            break
        stop = budget.allow()
        if stop:
            return Outcome("deferred", errors=[stop], calls=out.calls, usage=out.usage)
        try:
            limit = task.meta.get("max_tokens") or cfg.max_output_tokens.get(task.schema_name, 4000)
            if tools is not None:
                from . import agent
                reply = agent.complete(cfg, prompt.system, prompt.user, tools=tools, max_turns=cfg.max_tool_turns,
                                       allow=budget.allow, max_tokens=limit, model=model, thinking=thinking, effort=effort)
            else:
                reply = call(cfg, prompt.system, prompt.user, max_tokens=limit, model=model, thinking=thinking, effort=effort)
        except providers.Deferred as e:
            return Outcome("deferred", errors=[str(e)], calls=out.calls, usage=out.usage)
        except providers.ProviderError as e:
            if effort != "default" and re.search(r"HTTP 4\d\d", str(e)) and re.search(r"effort|output_config", str(e), re.I):
                out.notes.append(f"effort {effort} was refused ({str(e)[:120]}), retried without it")
                effort = "default"
                continue
            if model != cfg.model and re.search(r"HTTP (400|404)", str(e)) and "model" in str(e).lower():
                out.notes.append(f"{model} was refused ({str(e)[:120]}), fell back to {cfg.model}")
                model = cfg.model
                continue
            out.errors.append(str(e))
            break
        budget.record(task, reply)
        out.calls += getattr(reply, "calls", 1) or 1
        out.tool_log = getattr(reply, "tool_log", [])
        out.seconds += reply.duration_s
        out.prompt, out.system_chars, out.raw, out.model = prompt.user, len(prompt.system), reply.text, reply.model
        out.reasoning = getattr(reply, "reasoning", "")
        for k, v in reply.usage.items():
            out.usage[k] = out.usage.get(k, 0) + v
        data, errors = parse_reply(task, reply.text)
        out.truncated = reply.truncated
        if errors:
            out.errors = errors + (["reply hit the output token limit"] if reply.truncated else [])
            if parse_retry and not reply.truncated:
                parse_retry = False
                continue
            data = None
            break
        out.errors = []
        if task.type in RESOLVE and data["status"] == "needs_context" and i + 1 < len(contexts):
            i += 1
            continue
        break

    if data:
        out.data = data
        _post_check(task, data, out)
    if out.data:  # failures without a reply are not cached, so the next run retries them
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"status": out.status, "data": out.data, "errors": out.errors}))
    return out


def report_dict(out: Outcome) -> dict:
    """Plain data for the PR body and the step summary."""
    d = {"status": out.status, "calls": out.calls, "cached": out.cached, "usage": out.usage, "errors": out.errors}
    if out.report:
        d["checks"] = [asdict(f) for f in out.report.findings]
        d["novel_lines"] = out.report.novel_lines
        d["metrics"] = out.report.metrics
    return d
