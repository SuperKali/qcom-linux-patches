"""One status issue per family and target: what the last run did and what needs a human.

The issue stays open while something needs attention and closes itself when a run comes back clean.
The family owners are mentioned only when the set of problems changes, so a known problem does not
notify again every night.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import subprocess

from . import log
from .model import NEEDS_CALL
from .commands import owners
from .layout import REPO_ROOT

LABEL = ("status", "0e8a16", "Health of the nightly runs, one issue per family and target")
MARK = re.compile(r"<!-- qlp-status ([0-9a-f]+) -->")
SHOW = 15
REASON = 110


def _gh(*args: str) -> str:
    token = os.environ.get("QLP_STATUS_TOKEN")
    env = {**os.environ, "GH_TOKEN": token} if token else None
    r = subprocess.run(["gh", *args], cwd=REPO_ROOT, capture_output=True, text=True, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])}: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def _esc(text: str) -> str:
    return text.replace("|", "\\|").replace("@", "&#64;").replace("<", "&lt;").replace(">", "&gt;")


def _short(text: str, limit: int = REASON) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " ..."


def _link(res: dict, c: dict) -> str:
    if c.get("url"):
        name = c.get("upstream_file") or (c.get("follows") or "").split(":")[1:2] or [res.get("source", "upstream")]
        return f"[{_esc(name if isinstance(name, str) else name[0])}]({c['url']})"
    repo = (c.get("origin") or res.get("repo", "")).removesuffix(".git")
    return f"[`{c['sha'][:12]}`]({repo}/commit/{c['sha']})" if repo.startswith("https://github.com/") else f"`{c['sha'][:12]}`"


def _details(title: str, header: list[str], rows: list[str], limit: int = SHOW) -> list[str]:
    out = ["", f"<details><summary>{title}</summary>", "", "| " + " | ".join(header) + " |", "|" + "|".join([":--"] * len(header)) + "|"]
    out += rows[:limit]
    if len(rows) > limit:
        out.append("| " + " | ".join([""] * (len(header) - 1) + [f"and {len(rows) - limit} more in the log"]) + " |")
    return out + ["", "</details>"]


def problems_of(res: dict) -> list[str]:
    out = []
    if res.get("crashed"):
        out.append(f"The run crashed: {res['crashed']}")
    out += res.get("problems", [])
    return out


def settled(c: dict) -> bool:
    """A copy the AI compared with upstream and found nothing to take in. Comes back when upstream changes it."""
    compared = c.get("compare") or {}
    items = compared.get("items") or []
    return (c["status"] == "maybe" and bool(items) and not compared.get("partial")
            and all(i["verdict"] == "keep-ours" for i in items))


def needs_call(c: dict) -> bool:
    return c["status"] in NEEDS_CALL and not settled(c)


def fingerprint(res: dict) -> str:
    """Changes when a problem or an item that needs a human appears or goes away, not when wording or counts move."""
    keys = sorted(re.sub(r"\d+", "N", p) for p in problems_of(res))
    keys += sorted(f"{c['status']}:{c['sha'][:12]}" for c in res.get("candidates", []) if needs_call(c))
    return hashlib.sha1("\n".join(keys).encode()).hexdigest()[:16]


def render(res: dict, log_url: str | None, run_url: str | None, prs: list[str]) -> str:
    fam = res["family"]
    cands = res.get("candidates", [])
    need = [c for c in cands if needs_call(c)]
    pending = [c for c in cands if c["status"] == "pending"]
    links = " · ".join(x for x in (f"[log]({log_url})" if log_url else "", f"[run]({run_url})" if run_url else "") if x)
    when = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    out = [f"Last run {when}" + (f" · {links}" if links else "")]
    if res.get("branch"):
        out.append(f"Tracking {res.get('source', '')} `{res['branch']}` on `{res.get('base', '')}`.")
    out += (["", "**Pull requests**", ""] + [f"- {_esc(p)}" for p in prs]) if prs else ["Pull requests: none open"]
    waiting = res.get("waiting") or []
    if waiting:
        out += ["", f"<details><summary>{len(waiting)} more wait until fewer than 10 are open</summary>", ""]
        out += [f"- {_esc(t)}" for t in waiting] + ["", "</details>"]
    probs = problems_of(res)
    out += ["", "**Problems**", ""] + ([f"- {_esc(p)}" for p in probs] if probs else ["None."])
    if res.get("where"):
        out += ["", "<details><summary>Where it crashed</summary>", "", "```", res["where"], "```", "", "</details>"]
    if need:
        first = [c for c in need if c["status"] != "waits"]
        counts = {}
        for c in need:
            counts[c["status"].replace("_", " ")] = counts.get(c["status"].replace("_", " "), 0) + 1
        out += ["", f"**{len(need)} {'item needs' if len(need) == 1 else 'items need'} your call**: "
                + ", ".join(f"{n} {s}" for s, n in sorted(counts.items(), key=lambda x: -x[1])), "",
                f"Skip one for good in `decisions/{fam}/{res['target']}.yaml`, or take it by hand. "
                "Commits that wait follow the one they depend on.", "",
                "| Upstream | Subject | Status | Why |", "|:--|:--|:--|:--|"]
        row = lambda c: f"| {_link(res, c)} | {_esc(c['subject'])} | {c['status'].replace('_', ' ')} | {_esc(_short(c['reason']))} |"
        out += [row(c) for c in first[:SHOW]]
        rest = first[SHOW:] + [c for c in need if c["status"] == "waits"]
        if rest:
            out += _details(f"{len(rest)} more", ["Upstream", "Subject", "Status", "Why"], [row(c) for c in rest], 60)
    explained = [c for c in cands if c["status"] in NEEDS_CALL and c.get("compare")]
    if explained:
        calm = sum(1 for c in explained if settled(c))
        if calm:
            out += ["", f"Nothing to take in {calm} of our copies that differ from upstream: the AI kept ours for every "
                    "difference. They come back when upstream changes them."]
        rows = []
        for c in explained:
            name = c.get("upstream_file") or c["subject"]
            for i in c["compare"]["items"]:
                ev = ", ".join(i.get("evidence") or []) or "-"
                rows.append(f"| `{_esc(name)}` | {_esc(i['change'])} | {i['verdict']} | {_esc(i['why'])} | {_esc(ev)} |")
        out += _details(f"Why {len(explained)} of our copies differ from upstream", ["File", "Difference", "Verdict", "Why", "Evidence"],
                        rows, 60)
    skipped = [c for c in cands if c["status"] == "skipped"]
    if skipped:
        out += _details(f"{len(skipped)} skipped this run", ["Upstream", "Subject", "Why"],
                        [f"| {_link(res, c)} | {_esc(c['subject'])} | {_esc(_short(c['reason']))} |" for c in skipped], 60)
    if res.get("notes"):
        out += ["", "**Notes**", ""] + [f"- {_esc(n)}" for n in res["notes"]]
    later = [c for c in pending if c["reason"].startswith("over the")]
    if later:
        out += _details(f"{len(later)} picked, past the patch limit of one run", ["Upstream", "Subject"],
                        [f"| {_link(res, c)} | {_esc(c['subject'])} |" for c in later])
        out.append("They are tried once the open pull requests are merged or closed.")
    if len(pending) > len(later):
        n = len(pending) - len(later)
        out += ["", f"{n} {'commit waits' if n == 1 else 'commits wait'} for the AI, the next run picks them up."]
    out += ["", f"<!-- qlp-status {fingerprint(res)} -->"]
    return "\n".join(out) + "\n"


def update(res: dict, log_url: str | None, prs: list[str]) -> None:
    fam, tgt = res["family"], res["target"]
    title = f"Status: {fam}/{tgt}"
    server, repo, run = (os.environ.get(k, "") for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    run_url = f"{server}/{repo}/actions/runs/{run}" if server and repo and run else None
    text = render(res, log_url, run_url, prs)
    attention = bool(problems_of(res) or any(needs_call(c) for c in res.get("candidates", [])))
    mention = " ".join(f"@{o}" for o in owners(fam))
    _gh("label", "create", LABEL[0], "--color", LABEL[1], "--description", LABEL[2], "--force")
    found = json.loads(_gh("issue", "list", "--label", LABEL[0], "--state", "all", "--limit", "50",
                           "--json", "number,title,state,body") or "[]")
    issue = next((i for i in found if i["title"] == title), None)
    body_file = REPO_ROOT / ".cache" / f"status-{fam}-{tgt}.md"
    body_file.parent.mkdir(parents=True, exist_ok=True)
    body_file.write_text(text)
    if issue is None:
        if not attention:
            log.ok(f"{title}: all clear")
            return
        url = _gh("issue", "create", "--title", title, "--label", LABEL[0], "--body-file", str(body_file))
        if mention:
            _gh("issue", "comment", url, "--body", f"{mention} the nightly run needs a look, see above.")
        log.ok(f"opened {url}")
        return
    num = str(issue["number"])
    old = MARK.search(issue.get("body") or "")
    _gh("issue", "edit", num, "--body-file", str(body_file))
    if attention:
        if issue["state"] != "OPEN":
            _gh("issue", "reopen", num)
        if not old or old.group(1) != fingerprint(res):
            lead = f"{mention} " if mention else ""
            _gh("issue", "comment", num, "--body", f"{lead}something changed in the last run, the issue text is up to date.")
        log.warn(f"{title}: needs a look (#{num})")
    elif issue["state"] == "OPEN":
        _gh("issue", "comment", num, "--body", "The last run came back clean, closing.")
        _gh("issue", "close", num)
        log.ok(f"{title}: all clear, closed #{num}")
    else:
        log.ok(f"{title}: all clear")
