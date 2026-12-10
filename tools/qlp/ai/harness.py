"""Run one AI task: memo, budget, single call, parse, deterministic checks."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .. import prose
from . import memo, providers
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


def usage_id() -> str:
    """Who writes the usage log: QLP_USAGE_ID (<family>-<target> in CI), else local. One folder per writer, so
    parallel jobs never write the same file and their caches merge without conflicts."""
    raw = os.environ.get("QLP_USAGE_ID", "").strip()
    return re.sub(r"[^A-Za-z0-9._-]", "_", raw).strip(".") or "local"


def usage_log(state_dir: Path, writer: str | None = None) -> Path:
    """<state>/usage/<writer>/YYYY-MM.jsonl"""
    return state_dir / "usage" / (writer or usage_id()) / f"{dt.date.today():%Y-%m}.jsonl"


class Budget:
    """Counts calls per run and in a rolling window that matches the provider quota (5 hours on the Z.ai Coding Plan).
    The log lives in the bot state, one JSON line per call, one file per month and writer. The window sums every
    writer under usage/, the old flat usage/YYYY-MM.jsonl included."""

    def __init__(self, cfg: AIConfig, log: Path):
        self.cfg, self.log = cfg, log
        self.root = next((d for d in log.parents if d.name == "usage"), log.parent)

    @property
    def run_calls(self) -> int:
        return _RUN_CALLS

    def in_window(self) -> int:
        now = dt.datetime.now(dt.timezone.utc)
        since = (now - dt.timedelta(hours=self.cfg.window_hours)).isoformat(timespec="seconds")
        months = {f"{now:%Y-%m}.jsonl", f"{(now.replace(day=1) - dt.timedelta(days=1)):%Y-%m}.jsonl"}
        files = [f for f in self.root.rglob("*.jsonl") if f.name in months] if self.root.is_dir() else []
        n = 0
        for f in files:
            if f.is_file():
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
        from . import quota
        stop = quota.stop_reason(self.cfg)
        if stop:
            return stop
        if self.cfg.run_cap and self.run_calls + extra >= self.cfg.run_cap:
            return f"run budget of {self.cfg.run_cap} calls used"
        if self.cfg.max_calls_per_window and self.in_window() + extra >= self.cfg.max_calls_per_window:
            return f"budget of {self.cfg.max_calls_per_window} calls in {self.cfg.window_hours} hours used"
        return None

    def record(self, task: Task, reply: providers.Reply) -> None:
        self.record_calls(task.id, task.type, reply.model, getattr(reply, "calls", 1) or 1, reply.usage, reply.duration_s)

    def record_calls(self, task_id: str, task_type: str, model: str, n: int, usage: dict | None = None, seconds: float = 0.0) -> None:
        """Count n provider calls in this run and in the usage log."""
        global _RUN_CALLS
        if n <= 0:
            return
        entry = {"day": dt.date.today().isoformat(), "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                 "task": task_id, "type": task_type, "model": model, **(usage or {}), "seconds": seconds, "calls": n}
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
        issues = [i for f in ("title", "text", "test") for i in prose.lint(data[f])]
        if issues:
            out.status = "needs_human"
            out.errors.append(f"description dropped: {issues[0]}")
        return
    if task.type in ("T6", "T7"):
        expected = task.meta.get("shas")
        if expected is None:
            return
        key = "items"
        data[key], unknown, missing = match_shas(data[key], list(expected))
        if unknown:
            out.notes.append(f"ignored {len(unknown)} item(s) for commits not in the batch")
        if missing:
            out.notes.append(f"no answer for {len(missing)} commit(s), they are asked again")
        if not data[key]:
            out.status = "needs_human"
            out.errors.append("reply has no item for any commit in the batch")


def match_shas(items: list[dict], expected: list[str]) -> tuple[list[dict], list[str], list[str]]:
    """Put items in input order, accepting a unique sha prefix of 7+ chars, or a mistyped sha whose first 7 chars are
    unique in the batch. Returns items, unknown, missing."""
    by_sha: dict[str, dict] = {}
    unknown = []
    for item in items:
        got = str(item.get("sha", "")).strip().lower()
        hits = [e for e in expected if len(got) >= 7 and e.startswith(got)] if got not in expected else [got]
        if not hits and len(got) >= 7:
            hits = [e for e in expected if e.startswith(got[:7])]
        if len(hits) != 1 or hits[0] in by_sha:
            unknown.append(got)
            continue
        item["sha"] = hits[0]
        by_sha[hits[0]] = item
    return [by_sha[e] for e in expected if e in by_sha], unknown, [e for e in expected if e not in by_sha]

def _negative(errors: list[str], truncated: bool) -> str:
    """Short reason when a failure would repeat with the same inputs, empty when it may pass next time."""
    if truncated:
        return "reply hit the output token limit"
    text = " ".join(errors)
    if re.search(r"HTTP (400|413|422)\b", text) and not providers._quota(text):
        return text[:160]
    if errors and all(e.startswith(("reply ", "$")) for e in errors):
        return errors[0][:160]
    return ""


def _read_cache(book: memo.Memo, key: str, legacy: Path, days: int) -> dict | None:
    saved = book.get("calls", key, [legacy])
    if saved is None:
        return None
    if saved.get("negative") and not saved.get("retry_after"):  # written before the memo: aged by "at"
        try:
            at = dt.datetime.fromisoformat(saved["at"])
        except (KeyError, TypeError, ValueError):
            return None
        if dt.datetime.now(dt.timezone.utc) - at > dt.timedelta(days=days):
            return None
    return saved


class Deferral:
    """Set once the AI defers in this run (quota, rate limit, run time or budget). Every later task returns
    "deferred" at once instead of waiting through its own retries, cached answers are still served."""

    def __init__(self) -> None:
        self.reason = ""
        self._lock = threading.Lock()

    def set(self, reason: str) -> None:
        with self._lock:
            if not self.reason:
                self.reason = reason or "the AI deferred"

    def clear(self) -> None:
        with self._lock:
            self.reason = ""

    def __bool__(self) -> bool:
        return bool(self.reason)


DEFERRED = Deferral()


def run(task: Task, cfg: AIConfig, state_dir: Path, call=providers.complete, tools=None) -> Outcome:
    """tools: an agent.Toolbox to let the model look things up, one provider call per turn.
    task.meta may set max_turns (lookup turns), max_calls (calls this task may spend) and max_tools_per_turn."""
    if cfg.mode == "off":
        return Outcome("needs_human", errors=["AI is off (ai.yaml mode: off)"])
    model = cfg.model_for(task.schema_name)
    thinking = cfg.thinking_for(task.schema_name)
    effort = task.meta.get("effort") or cfg.effort_for(task.schema_name)
    key = task.cache_key(model + ':' + thinking + ':' + effort, tools is not None)
    book = memo.Memo(state_dir)
    saved = _read_cache(book, key, state_dir / "cache" / f"{key}.json", cfg.retry_days)
    if saved:
        out = Outcome(saved["status"], data=saved["data"], errors=saved["errors"], cached=True,
                      truncated=bool(saved.get("truncated")))
        if saved.get("negative"):
            out.notes.append(f"failed on {saved['at'][:10]} with the same inputs, asked again after {cfg.retry_days} days")
        if out.data:
            _post_check(task, out.data, out)
        return out
    if DEFERRED:
        return Outcome("deferred", errors=[DEFERRED.reason])

    budget = Budget(cfg, usage_log(state_dir))
    contexts = [cfg.context_lines] + ([cfg.context_lines_retry] if task.type in RESOLVE and task.files else [])
    out, data, parse_retry = Outcome("needs_human"), None, True
    max_turns = task.meta.get("max_turns", cfg.max_tool_turns)
    cap = task.meta.get("max_calls")
    spent = [0]  # calls of this task, recorded

    def allow(n: int = 0) -> str | None:
        if cap is not None and spent[0] + n >= cap:
            return f"task budget of {cap} calls used"  # this task only, the run goes on
        stop = budget.allow(n)
        if stop:
            DEFERRED.set(stop)
        return stop

    history: list | None = None
    i = 0
    while i < len(contexts):
        task.context_lines = contexts[i]
        prompt = render(task)
        size_kb = len(prompt.user.encode()) // 1024
        if size_kb > cfg.max_prompt_kb:
            out.errors.append(f"prompt is {size_kb} KB, over the {cfg.max_prompt_kb} KB limit, resolve by hand")
            break
        stop = allow()
        if stop:
            return Outcome("deferred", errors=[stop], calls=out.calls, usage=out.usage)
        limit = task.meta.get("max_tokens") or cfg.max_output_tokens.get(task.schema_name, 4000)
        meter: dict = {"calls": 0, "usage": {}}
        try:
            if tools is not None:
                from . import agent
                reply = agent.complete(cfg, prompt.system, prompt.user, tools=tools, max_turns=-1 if history else max_turns,
                                       allow=allow, max_tokens=limit, model=model, thinking=thinking, effort=effort,
                                       nonce=prompt.nonce, meter=meter, history=history,
                                       max_tools_per_turn=task.meta.get("max_tools_per_turn", 0))
            else:
                reply = call(cfg, prompt.system, prompt.user, max_tokens=limit, model=model, thinking=thinking, effort=effort)
                meter = {"calls": getattr(reply, "calls", 1) or 1, "usage": dict(reply.usage)}
        except providers.Deferred as e:
            if not str(e).startswith("task budget"):
                DEFERRED.set(str(e))
            return Outcome("deferred", errors=[str(e)], calls=out.calls + meter["calls"], usage=out.usage)
        except providers.ProviderError as e:
            out.calls += meter["calls"]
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
        finally:  # every call sent counts, also when the loop above raised half way
            if meter["calls"]:
                spent[0] += meter["calls"]
                budget.record_calls(task.id, task.type, model, meter["calls"], meter["usage"])
        out.calls += meter["calls"]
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
                if tools is not None and getattr(reply, "messages", None):  # one more turn on the same conversation
                    history = reply.messages + [{"role": "user", "content": "That reply did not match the schema ("
                                                 + errors[0][:200] + "). Reply now with the JSON object only."}]
                continue
            data = None
            break
        out.errors = []
        if task.type in RESOLVE and data["status"] == "needs_context" and i + 1 < len(contexts):
            i += 1
            history = None
            continue
        break

    if data:
        out.data = data
        _post_check(task, data, out)
    if out.data:
        book.put("calls", key, {"status": out.status, "data": out.data, "errors": out.errors})
    else:
        reason = _negative(out.errors, out.truncated)
        if reason:  # deterministic failure: same inputs, same failure, so it waits a week before costing again
            book.put("calls", key, {"status": out.status, "data": None, "errors": out.errors, "negative": True,
                                    "reason": reason, "truncated": out.truncated, "at": memo.now()},
                     retry_days=cfg.retry_days)
    return out


def report_dict(out: Outcome) -> dict:
    """Plain data for the PR body and the step summary."""
    d = {"status": out.status, "calls": out.calls, "cached": out.cached, "usage": out.usage, "errors": out.errors}
    if out.report:
        d["checks"] = [asdict(f) for f in out.report.findings]
        d["novel_lines"] = out.report.novel_lines
        d["metrics"] = out.report.metrics
    return d
