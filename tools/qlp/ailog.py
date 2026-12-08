"""Compact logs for the AI steps: one line per call, small verdict tables, raw calls kept apart, run totals.

Prompts and replies do not go inline. Each call is appended to a JSON lines file (QLP_AI_CALLS, by default
ai-calls.jsonl in RUNNER_TEMP or .cache) and the variable part is printed in one collapsed group per pass.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path

from rich import box
from rich.markup import escape
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from . import log
from .layout import REPO_ROOT

NOISE = ("reply contains no JSON object", "reply hit the output token limit")


@dataclass
class Stats:
    calls: int = 0
    output: int = 0
    seconds: float = 0.0
    wasted: int = 0
    cut: int = 0


STATS: dict[str, Stats] = {}  # key "<step>:<pass>", for example "assessment:1"
_raw: list[dict] = []
_LOCK = threading.Lock()


def calls_file() -> Path:
    if os.environ.get("QLP_AI_CALLS"):
        return Path(os.environ["QLP_AI_CALLS"])
    return Path(os.environ.get("RUNNER_TEMP") or REPO_ROOT / ".cache") / "ai-calls.jsonl"


def plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "es" if word.endswith(("ch", "sh")) else "s")


def tokens(n: int) -> str:
    return f"{n / 1000:.0f}k" if n >= 10000 else f"{n:,}".replace(",", " ")


def duration(seconds: float) -> str:
    return f"{seconds / 60:.0f} min" if seconds >= 90 else f"{seconds:.0f} s"


def section(title: str, sub: str = "") -> None:
    log.console.print()
    log.console.print(Rule(Text.assemble((title, "bold cyan"), ("  " + sub if sub else "", "dim")), style="cyan", align="left"))


def heading(title: str, sub: str = "") -> None:
    log.console.print()
    log.console.print(f"[bold]{title}[/]" + (f"  [dim]{sub}[/]" if sub else ""))


ROW = "{time:<6} {call:<6} {items:>5}  {result:<13} {tokens:>10}  {secs:>7}  {note}"


def call_header() -> None:
    head = ROW.format(time="time", call="call", items="items", result="result", tokens="tokens out", secs="seconds", note="note")
    log.console.print(f"[dim]{head}\n{'─' * 72}[/]")


def call(key: str, name: str, items: int, res, note: str = "") -> None:
    """One line for one AI call. The raw prompt and reply are kept for the collapsed group and the calls file."""
    with _LOCK:
        _call(key, name, items, res, note)


def _call(key: str, name: str, items: int, res, note: str) -> None:
    s = STATS.setdefault(key, Stats())
    out = res.usage.get("output", 0)
    if res.cached:
        result, style = "cached", "dim"
    elif res.status == "ok" and res.data:
        result, style = "ok", "green"
    elif res.truncated:
        result, style = "cut at limit", "yellow"
        s.cut += 1
        s.wasted += out
    elif res.status == "deferred":
        result, style = "deferred", "yellow"
    else:
        result, style = "rejected", "red"
        s.wasted += out
    s.calls += res.calls
    s.output += out
    s.seconds += res.seconds
    now = dt.datetime.now(dt.timezone.utc).strftime("%H:%M")
    tok, secs = (tokens(out), f"{res.seconds:.0f}") if res.calls else ("", "")
    log.console.print(f"[dim]{now:<6}[/] {name:<6} {items:>5}  [{style}]{result:<13}[/] {tok:>10}  {secs:>7}  {note}", highlight=False)
    for e in res.notes + [e for e in res.errors if not (res.truncated and e in NOISE)]:
        log.console.print(f"{'':<15}[dim]{escape(e)}[/]", highlight=False)
    if res.prompt or res.raw:
        start = res.prompt.find("<data-")
        entry = {"step": key, "call": name, "status": result, "calls": res.calls, "usage": res.usage, "seconds": round(res.seconds),
                 "model": res.model, "sent": res.prompt[start:] if start >= 0 else res.prompt, "reply": res.raw,
                 "lookups": getattr(res, "tool_log", [])}
        if res.truncated and getattr(res, "reasoning", ""):  # the end of a runaway reasoning shows where it got stuck
            entry["reply"] = (res.raw or "") + "\n[reasoning, last 1500 chars]\n" + res.reasoning[-1500:]
        _raw.append(entry)
        path = calls_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(log.redact(json.dumps({**entry, "prompt": res.prompt, "reasoning": getattr(res, "reasoning", "")})) + "\n")


def flush_raw(title: str) -> None:
    """Print the calls of the pass that just ended in one collapsed group."""
    if not _raw:
        return
    with log.group(f"{title}: data sent and raw replies (full prompts in {calls_file().name})", timing=False):
        for e in _raw:
            log.console.print(f"[bold]{e['call']}[/] [dim]{e['status']}, {e['model']}[/]")
            log.console.print(e["sent"], markup=False, highlight=False)
            if e.get("lookups"):
                log.console.print("[dim]lookups:[/] " + escape(", ".join(e["lookups"])), highlight=False)
            log.console.print("[dim]reply:[/]")
            log.console.print(e["reply"] or "(empty)", markup=False, highlight=False)
            log.console.print()
    _raw.clear()


def table(columns: list[tuple[str, dict]], rows: list[list[str]], title: str = "", rounded: bool = False) -> None:
    """Columns are (name, rich column options). Rows hold rich markup."""
    if not rows:
        return
    if rounded:
        t = Table(box=box.ROUNDED, header_style="bold", padding=(0, 1), title=title or None, title_justify="left", title_style="bold")
    else:
        t = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, header_style="dim", padding=(0, 1),
                  title=title or None, title_justify="left", title_style="bold")
    for name, opts in columns:
        t.add_column(name, **{"no_wrap": True, **opts})
    for r in rows:
        t.add_row(*r)
    if title:
        log.console.print()
    log.console.print(t)


COMMIT_COLS = [("commit", {"style": "dim", "min_width": 12}), ("subject", {"max_width": 60, "overflow": "ellipsis"}),
               ("why", {"style": "dim", "max_width": 60, "overflow": "ellipsis"})]


def verdicts(title: str, rows: list[tuple[str, str, str, str]]) -> None:
    """rows: (styled verdict, sha, subject, why). Subject and why are escaped when the row names a commit."""
    table([("verdict", {"min_width": 12})] + COMMIT_COLS,
          [[v, sha[:12], escape(subject) if sha else subject, escape(why) if sha else why] for v, sha, subject, why in rows], title)


def totals(prefix: str) -> Stats:
    t = Stats()
    for key, s in STATS.items():
        if key.split(":")[0] == prefix:
            t.calls += s.calls
            t.output += s.output
            t.seconds += s.seconds
            t.wasted += s.wasted
            t.cut += s.cut
    return t


def step_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(markdown + "\n")
