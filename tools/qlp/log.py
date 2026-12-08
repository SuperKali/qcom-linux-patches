"""Structured, colored logs for the terminal and GitHub Actions, teed to a file for the paste server.

Set QLP_LOG_FILE to also append everything to that file with ANSI colors. Values of the variables
listed in SECRET_ENVS (plus QLP_SECRET_ENVS) are replaced with *** before anything is written.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import platform
import re
import subprocess
import sys
import time
import urllib.request

from rich.console import Console
from rich.text import Text

CREDENTIALS = re.compile(r"(https?://)[^/@\s]+@")


def hide(text: str) -> str:
    """Drop credentials from URLs before anything reaches the log."""
    return CREDENTIALS.sub(r"\1***@", text)

CI = os.environ.get("GITHUB_ACTIONS") == "true"
SECRET_ENVS = ["QLP_AI_API_KEY", "QLP_APP_PRIVATE_KEY", "GH_TOKEN", "GITHUB_TOKEN", "ACTIONS_RUNTIME_TOKEN"]
PASTE_URL = os.environ.get("QLP_PASTE_URL", "https://paste.superkali.me/log")


def secrets() -> list[str]:
    names = SECRET_ENVS + [n for n in os.environ.get("QLP_SECRET_ENVS", "").split(",") if n]
    values = []
    for name in names:
        value = os.environ.get(name, "")
        values += [v for v in ([value] + value.splitlines()) if len(v.strip()) >= 8]
    return sorted(set(values), key=len, reverse=True)


PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "***private key***"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "***"),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,})\b"), "***"),
    (re.compile(r"(?i)\b(bearer|token|x-api-key|authorization)([\s:=\"']+)[A-Za-z0-9._~+/=-]{16,}"), r"\1\2***"),
    (re.compile(r"(?<=://)[^/@\s:]+:[^/@\s]+@"), "***@"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "***jwt***"),
]
HOME = os.path.expanduser("~")


def redact(text: str) -> str:
    """Secret values from the environment, token-like strings, URL credentials and the local home path."""
    for value in secrets():
        text = text.replace(value, "***")
    for pattern, repl in PATTERNS:
        text = pattern.sub(repl, text)
    if not CI and HOME not in ("/", ""):
        text = text.replace(HOME, "~")
    return text


class Tee:
    """File-like object for rich: stdout plus an optional log file, both redacted."""

    def __init__(self, stream, path: str | None):
        self.stream = stream
        self.file = open(path, "a", encoding="utf-8") if path else None

    def write(self, text: str) -> int:
        clean = redact(text)
        self.stream.write(clean)
        if self.file:
            self.file.write(clean)
        return len(text)

    def flush(self) -> None:
        self.stream.flush()
        if self.file:
            self.file.flush()

    def isatty(self) -> bool:
        return self.stream.isatty() or CI

    def fileno(self) -> int:
        return self.stream.fileno()


# GitHub renders ANSI colors in job logs, so colors stay on in CI. Pipes would fall back to 80 columns.
console = Console(file=Tee(sys.stdout, os.environ.get("QLP_LOG_FILE")), highlight=False, force_terminal=CI or sys.stdout.isatty() or bool(os.environ.get("QLP_LOG_FILE")),
                  width=None if sys.stdout.isatty() else 160, log_path=False)


def _stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")


def _annotate(kind: str, title: str, msg: str, file: str | None = None) -> None:
    if CI:
        loc = f" file={file}," if file else ""
        # Annotations go to the raw stream: rich would wrap or color them and GitHub would not parse them.
        sys.stdout.write(f"::{kind}{loc} title={title}::{redact(msg).replace(chr(10), '%0A')}\n")
        sys.stdout.flush()


def annotate(kind: str, title: str, msg: str) -> None:
    """A GitHub warning or error annotation without a console line."""
    _annotate(kind, title, msg)


def safe(msg: str) -> Text:
    """Our messages carry rich markup, but they also embed build output, subjects and AI text that may contain
    brackets. A message that does not parse as markup is printed as plain text instead of crashing the run."""
    try:
        text = Text.from_markup(msg)
        console.render_str(msg)  # an unknown style only fails at render time
        return text
    except Exception:  # rich raises MarkupError, StyleSyntaxError and others
        return Text(msg)


def _line(tag: str, msg: str) -> None:
    console.print(Text.assemble(Text.from_markup(f"[dim]{_stamp()}[/] {tag}"), safe(msg)), highlight=False)


def info(msg: str) -> None:
    _line("", msg)


def ok(msg: str) -> None:
    _line("[green]ok[/]    ", msg)


def warn(msg: str, title: str = "qlp", file: str | None = None) -> None:
    _line("[yellow]warn[/]  ", msg)
    _annotate("warning", title, msg, file)


def error(msg: str, title: str = "qlp", file: str | None = None) -> None:
    _line("[bold red]error[/] ", msg)
    _annotate("error", title, msg, file)


_depth = 0


@contextlib.contextmanager
def group(title: str, timing: bool = True):
    """Collapsible group in GitHub Actions, a ruled section elsewhere. Prints the elapsed time.
    GitHub cannot nest groups, so an inner group becomes a plain heading."""
    global _depth
    start = time.monotonic()
    outer = CI and _depth == 0
    _depth += 1
    if outer:
        sys.stdout.flush()
        print(f"::group::{title}", flush=True)
        if console.file.file:
            console.file.file.write(f"\n\x1b[1;36m== {title}\x1b[0m\n")
    elif CI:
        console.print(Text.assemble(("-- ", "bold cyan"), safe(title)), highlight=False)
    else:
        console.rule(Text.assemble(safe(title)), align="left")
    try:
        yield
    finally:
        _depth -= 1
        if timing:
            console.print(f"[dim]{_stamp()} {title}: {time.monotonic() - start:.1f} s[/]")
        if outer:
            sys.stdout.flush()
            print("::endgroup::", flush=True)


def _cmd(*args: str) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=10).stdout.strip().splitlines()[0]
    except Exception:
        return "?"


def header(command: str) -> None:
    """Context that makes a pasted log useful on its own."""
    from .layout import REPO_ROOT

    run = ""
    if CI:
        run = f"{os.environ.get('GITHUB_SERVER_URL')}/{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ.get('GITHUB_RUN_ID')}"
    rows = [
        ("command", f"qlp {hide(command)}"),
        ("qlp", _cmd("git", "-C", str(REPO_ROOT), "describe", "--always", "--dirty")),
        ("run", run or "local"),
        ("event", f"{os.environ.get('GITHUB_EVENT_NAME', '-')} {os.environ.get('GITHUB_REF', '')}".strip()),
        ("host", f"{platform.system()} {platform.release()} {platform.machine()}" + (f", {os.environ.get('RUNNER_NAME')}" if CI else "")),
        ("python", platform.python_version()),
        ("git", _cmd("git", "--version")),
        ("patch", _cmd("patch", "--version")),
        ("started", dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")),
    ]
    width = max(len(k) for k, _ in rows)
    console.print("[bold]qlp[/] " + "[dim]" + "-" * 60 + "[/]")
    for k, v in rows:
        console.print(f"  [cyan]{k.ljust(width)}[/]  {v}")


def paste(path: str, url: str = PASTE_URL) -> str:
    """Upload a log (ANSI kept, secrets redacted) and return its URL."""
    with open(path, encoding="utf-8", errors="replace") as f:
        data = redact(f.read()).encode()
    # The paste server rejects the anonymous urllib agent, so qlp names itself.
    req = urllib.request.Request(url, data=data, headers={"content-type": "text/plain; charset=utf-8", "user-agent": "qlp/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode().strip()
