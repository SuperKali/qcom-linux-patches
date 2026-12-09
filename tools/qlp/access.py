"""Probe the channels the tracker reads from, with standard clients and their default user agents.

A channel that answers with a bot challenge counts as unavailable. Nothing here tries to get past one.
"""

from __future__ import annotations

import datetime as dt
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import log
from .layout import FAMILIES_DIR, REPO_ROOT

KORG = "https://git.kernel.org/pub/scm/linux/kernel/git"
GIT_CHANNELS = [
    ("mainline", "GitHub torvalds/linux", "https://github.com/torvalds/linux.git", "HEAD"),
    ("mainline", "git.kernel.org torvalds", f"{KORG}/torvalds/linux.git", "HEAD"),
    ("stable", "GitHub gregkh/linux", "https://github.com/gregkh/linux.git", "refs/heads/linux-7.3.y"),
    ("stable", "git.kernel.org stable", f"{KORG}/stable/linux.git", "refs/heads/linux-7.3.y"),
    ("next", "git.kernel.org linux-next", f"{KORG}/next/linux-next.git", "refs/heads/master"),
    ("qcom", "git.kernel.org qcom", f"{KORG}/qcom/linux.git", "HEAD"),
    ("msm", "freedesktop drm/msm", "https://gitlab.freedesktop.org/drm/msm.git", "HEAD"),
    ("lore", "lore linux-arm-msm epoch 0", "https://lore.kernel.org/linux-arm-msm/0", "HEAD"),
]
HTTP_CHANNELS = [
    ("lore", "lore grokmirror manifest", "https://lore.kernel.org/manifest.js.gz"),
    ("lore", "patchew REST API", "https://patchew.org/api/v1/projects/"),
]
CHALLENGE = re.compile(rb"anubis|making sure you('|&#39;)re not a bot|proof-of-work", re.I)
LINK = re.compile(r"^Link: https://(?:lore\.kernel\.org|patch\.msgid\.link)/(?:r/)?(?:all/)?([^\s/]+@[^\s/]+)", re.M)


@dataclass
class Probe:
    area: str
    channel: str
    method: str
    result: str  # ok | challenge | blocked | error | skipped
    detail: str
    seconds: float


def _git(area: str, name: str, url: str, ref: str) -> Probe:
    start = time.monotonic()
    try:
        r = subprocess.run(["git", "ls-remote", url, ref], capture_output=True, text=True, timeout=90,
                           env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin:/usr/local/bin"})
    except subprocess.TimeoutExpired:
        return Probe(area, name, "git ls-remote", "error", "timeout after 90 s", 90.0)
    took = round(time.monotonic() - start, 1)
    if r.returncode == 0 and r.stdout.strip():
        return Probe(area, name, "git ls-remote", "ok", r.stdout.split()[0][:12], took)
    err = (r.stderr.strip().splitlines() or ["no output"])[-1][:120]
    result = "blocked" if re.search(r"403|429|denied", err) else "error"
    return Probe(area, name, "git ls-remote", result, err, took)


def _http(area: str, name: str, url: str) -> Probe:
    start = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            body = r.read(65536)
            took = round(time.monotonic() - start, 1)
            if CHALLENGE.search(body):
                return Probe(area, name, "HTTPS GET", "challenge", "bot challenge page", took)
            return Probe(area, name, "HTTPS GET", "ok", f"HTTP {r.status}, {r.headers.get('content-type', '?')}", took)
    except urllib.error.HTTPError as e:
        body = e.read(65536)
        took = round(time.monotonic() - start, 1)
        if CHALLENGE.search(body):
            return Probe(area, name, "HTTPS GET", "challenge", f"HTTP {e.code}, bot challenge page", took)
        return Probe(area, name, "HTTPS GET", "blocked" if e.code in (403, 429) else "error", f"HTTP {e.code}", took)
    except (urllib.error.URLError, TimeoutError) as e:
        return Probe(area, name, "HTTPS GET", "error", str(e)[:120], round(time.monotonic() - start, 1))


def sample_msgid() -> str | None:
    for patch in sorted(FAMILIES_DIR.glob("*/targets/*/archive/*.patch")):
        m = LINK.search(patch.read_text(errors="replace"))
        if m:
            return m.group(1)
    return None


def _b4(msgid: str | None) -> Probe:
    if not shutil.which("b4"):
        return Probe("lore", "b4 mbox", "b4", "skipped", "b4 is not installed", 0.0)
    if not msgid:
        return Probe("lore", "b4 mbox", "b4", "skipped", "no Link: tag found in the patches", 0.0)
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        try:
            r = subprocess.run(["b4", "-q", "mbox", "-o", tmp, msgid], capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return Probe("lore", "b4 mbox", "b4", "error", "timeout after 120 s", 120.0)
        took = round(time.monotonic() - start, 1)
        files = list(Path(tmp).glob("*.mbx"))
        if r.returncode == 0 and files and files[0].stat().st_size > 0:
            return Probe("lore", "b4 mbox", "b4", "ok", f"thread of {msgid[:40]}", took)
        err = (r.stderr.strip().splitlines() or ["no mbox written"])[-1][:120]
        return Probe("lore", "b4 mbox", "b4", "challenge" if "anubis" in err.lower() else "error", err, took)


def run_all() -> list[Probe]:
    probes = [_git(*c) for c in GIT_CHANNELS] + [_http(*c) for c in HTTP_CHANNELS]
    probes.append(_b4(sample_msgid()))
    return probes


def markdown(probes: list[Probe], where: str) -> str:
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    rows = "\n".join(f"| {p.area} | {p.channel} | {p.method} | {p.result} | {p.detail.replace('|', '/')} | {p.seconds} |"
                     for p in probes)
    ok = sorted({p.area for p in probes if p.result == "ok"})
    missing = sorted({p.area for p in probes} - set(ok))
    return f"""# Access to upstream sources

The tracker reads kernel trees and mailing lists only through channels meant for automated use: git over HTTPS, the lore git mirrors and manifest, b4 and public APIs. Every probe uses the standard client with its default user agent. A channel that answers with a bot challenge is treated as unavailable, and the tracker falls back to the next one instead of trying to get past it.

Last probe: {now}, from {where}.

| Area | Channel | Method | Result | Detail | Seconds |
|:--|:--|:--|:--|:--|--:|
{rows}

Areas with at least one working channel: {", ".join(ok) or "none"}.
Areas with none: {", ".join(missing) or "none"}.

Run `./qlp access-check --out docs/access.md` to refresh this page.
"""


def _results(text: str) -> list[tuple[str, ...]]:
    """Area, channel and result of each row, the parts that change the meaning of the report."""
    rows = [[c.strip() for c in line.split("|")] for line in text.splitlines() if line.startswith("|")]
    return [(r[1], r[2], r[4]) for r in rows if len(r) > 6 and r[1] not in ("Area",) and not r[1].startswith(":--")]


def publish(report: Path, push_url: str, log_url: str | None) -> str:
    """A pull request with the new report when a channel changed its result. The run writes the report first."""
    from .pr import SOB, _held, _open_branch, _publish
    from .publish import branches

    branch, rel = "bot/access-report", str(report.relative_to(REPO_ROOT))
    new = report.read_text()
    branches.fetch_main(push_url)
    old = subprocess.run(["git", "show", f"{branches.MAIN}:{rel}"], cwd=REPO_ROOT, capture_output=True, text=True)
    if old.returncode == 0 and _results(old.stdout) == _results(new):
        log.ok("channel results unchanged, nothing to propose")
        return ""
    subprocess.run(["git", "checkout", "-q", "--", rel], cwd=REPO_ROOT)
    branches.start(branch, {report: new.encode()})
    branches.git("add", rel)
    branches.git("commit", "-q", "-m", "docs: refresh the upstream access report",
                 "-m", "Weekly probe of the git, lore and API channels the tracker reads from.", "--trailer", SOB)
    existing = _open_branch(branch)
    proposal = branches.proposal()
    result, who = branches.push(branch, push_url, bool(existing))
    if result == "held":
        return _held(branch, existing, who, proposal, "a newer probe")
    text = "Weekly probe of the channels the tracker uses for kernel trees and mailing lists. The results are in `docs/access.md`."
    text += f"\n\nFull log: {log_url}" if log_url else ""
    return _publish(branch, "docs: refresh the upstream access report", text, ["bot"], existing, result == "pushed", proposal=proposal)
