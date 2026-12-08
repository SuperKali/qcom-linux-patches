"""Turn a track result into the rolling pull request: one commit per patch, a short body, labels."""

from __future__ import annotations

import json
import re
import os
import subprocess
from pathlib import Path

from . import log, prose
from .labels import labels_for
from .layout import REPO_ROOT, target_dir

SOB = "Signed-off-by: SuperKali <hello@superkali.me>"
SHOW = 40


def _esc(text: str) -> str:
    """Table-safe and mention-safe: no pipes, no @handles, no raw HTML."""
    return text.replace("|", "\\|").replace("@", "&#64;").replace("<", "&lt;").replace(">", "&gt;")


def _link(repo: str, sha: str) -> str:
    base = repo.removesuffix(".git")
    return f"[`{sha[:12]}`]({base}/commit/{sha})" if base.startswith("https://github.com/") else f"`{sha[:12]}`"


def _n(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def _section(title: str, intro: str, header: list[str], rows: list[str], limit: int = SHOW) -> list[str]:
    out = ["", f"<details><summary>{title}</summary>", "", intro, "", "| " + " | ".join(header) + " |",
           "|" + "|".join([":--"] * len(header)) + "|"]
    out += rows[:limit]
    if len(rows) > limit:
        out.append("| " + " | ".join([""] * (len(header) - 1) + [f"and {len(rows) - limit} more in the full log"]) + " |")
    return out + ["", "</details>"]


def body(res: dict, log_url: str | None) -> str:
    fam, tgt, branch = res["family"], res["target"], res["branch"]
    repo = res["repo"].split("github.com/")[-1].removesuffix(".git")
    by = lambda st: [c for c in res["candidates"] if c["status"] == st]  # noqa: E731
    picked, conflicts, maybe, pending, skipped = by("picked"), by("conflict"), by("maybe"), by("pending"), by("skipped")
    def link(c: dict) -> str:  # patch-dir sources have local shas, link the file upstream instead
        if c.get("url"):
            return f"[{_esc(c.get('upstream_file') or (c.get('follows') or '').split(':')[0] or res['source'])}]({c['url']})"
        return _link(c.get("origin") or res["repo"], c["sha"])

    what = "Patches" if any(c.get("url") for c in res["candidates"]) else "Commits"
    out = [
        f"{what} from {repo} `{branch}` that the {fam} {tgt} series does not carry yet and that our boards need. "
        "Each one was checked against our kernel config and device tree, assessed by the AI for relevance, "
        "and cherry-picked onto our series as its own commit, so you can drop any of them.",
        "",
        "| Patch | Upstream | Subject | Hardware | Kind | Risk | Why |",
        "|:--|:--|:--|:--|:--|:--|:--|",
    ]
    for c in picked:
        a = c.get("ai") or {}
        out.append(f"| `{c['patch_file'] or c.get('overlay', '').rsplit('/', 1)[-1]}` | {link(c)} | {_esc(c['subject'])} | {_esc(a.get('hardware', '-'))} | "
                   f"{a.get('kind', '-')} | {a.get('risk', '-')} | {_esc(c['reason'])} |")
    reviewed = [c for c in picked if c.get("review")]
    if reviewed or res.get("review_summary"):
        notes = [c for c in reviewed if c["review"]["verdict"] != "ok"]
        out += ["", "**AI review.** " + _esc(res.get("review_summary") or "No summary.")]
        if notes:
            out += ["", "| Patch | Verdict | Notes | Test on the board |", "|:--|:--|:--|:--|"]
            out += [f"| `{c['patch_file']}` | {c['review']['verdict']} | {_esc(' '.join(c['review']['notes']))} | "
                    f"{_esc(c['review']['test'])} |" for c in notes]
        tests = [c for c in reviewed if c["review"]["verdict"] == "ok"]
        if tests:
            out += _section(f"Board tests for the other {_n(len(tests), 'patch', 'patches')}", "Suggested by the review, one per patch.",
                            ["Patch", "Test"], [f"| `{c['patch_file']}` | {_esc(c['review']['test'])} |" for c in tests])
    if conflicts:
        out += _section(f"{_n(len(conflicts), 'commit we need did', 'commits we need did')} not apply cleanly",
                        "They conflict with our series, do not build on our base, or wait for one of these. "
                        "Our base is older than the vendor branch, so many come back after the base bump.",
                        ["Upstream", "Subject", "Files", "Why"],
                        [f"| {link(c)} | {_esc(c['subject'])} | {_esc(', '.join(c['conflicts'][:4]))} | {_esc(c['reason'])} |"
                         for c in conflicts])
    if maybe:
        out += _section(f"{_n(len(maybe), 'item needs', 'items need')} your call",
                        f"The AI could not tell from the commit alone. Take them by hand, or skip them in `decisions/{fam}.yaml`.",
                        ["Upstream", "Subject", "Why"],
                        [f"| {link(c)} | {_esc(c['subject'])} | {_esc(c['reason'])} |" for c in maybe])
    explained = [c for c in maybe if c.get("compare")]
    if explained:
        rows = []
        for c in explained:
            name = c.get("upstream_file") or c["subject"]
            for i in c["compare"]["items"]:
                ev = "; ".join(i.get("evidence") or []) or "-"
                rows.append(f"| `{_esc(name)}` | {_esc(i['change'])} | {i['verdict']} | {_esc(i['why'])} | {_esc(ev)} |")
        out += _section(f"Why {_n(len(explained), 'of our copies differs', 'of our copies differ')} from upstream",
                        "Each difference traced to the patch, commit or pull request behind it.",
                        ["File", "Difference", "Verdict", "Why", "Evidence"], rows, limit=60)
    if pending:
        out += _section(f"{_n(len(pending), 'commit is', 'commits are')} waiting",
                        "Not assessed yet (AI quota) or over the per-run limit. The next run picks them up.",
                        ["Upstream", "Subject", "Why"],
                        [f"| {link(c)} | {_esc(c['subject'])} | {_esc(c['reason'])} |" for c in pending])
    if skipped:
        out += _section(f"{_n(len(skipped), 'commit was', 'commits were')} skipped",
                        "Not built in our kernel, device trees of other boards, or judged not useful for our boards.",
                        ["Upstream", "Subject", "Why"],
                        [f"| {link(c)} | {_esc(c['subject'])} | {_esc(c['reason'])} |" for c in skipped])
    out += ["", f"To skip a commit for good, list it in `decisions/{fam}.yaml`. Nothing here is merged without review."]
    if log_url:
        out += ["", f"Full log: {log_url}"]
    return "\n".join(out) + "\n"


CREDENTIALS = re.compile(r"(https?://)[^/@\s]+@")


def _hide(text: str) -> str:
    """Drop credentials from URLs before anything reaches the log."""
    return CREDENTIALS.sub(r"\1***@", text)


def _git(*args: str, env: dict | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, env=env)
    if r.returncode != 0:
        raise RuntimeError(_hide(f"git {' '.join(args)}: {r.stderr.strip()}"))
    return r.stdout.strip()


def _on_latest_main(branch: str, push_url: str, files: list[Path]) -> None:
    """Start the bot branch from main as it is now, not from the commit this run checked out.

    main may move during a long run. A branch built on the old commit differs from main in files the
    bot must not touch, such as workflows, and GitHub refuses the push from an app without that permission.
    """
    if os.environ.get("CI") != "true":
        raise RuntimeError("qlp pr resets the checkout to main and only runs in CI")
    saved = {f: f.read_bytes() for f in files if f.exists()}
    _git("fetch", "-q", push_url, "+refs/heads/main:refs/remotes/origin/main")
    _git("reset", "-q", "--hard")
    _git("clean", "-q", "-fd", "--", "families")
    _git("switch", "-q", "-C", branch, "refs/remotes/origin/main")
    for f, data in saved.items():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)


def _gh(*args: str) -> str:
    r = subprocess.run(["gh", *args], cwd=REPO_ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])}: {r.stderr.strip()}")
    return r.stdout.strip()


MANAGED = {"needs-human", "ai-picked", "deferred", "risk: high", "risk: medium", "risk: low"}


def _origin(res: dict, c: dict) -> str:
    """Where a pick comes from, in words a reader can follow: local shas of patch-dir and file-tree picks mean nothing."""
    if c.get("follows"):
        src, name, theirs = c["follows"].split(":")
        return f"Sync of {name} with {src.split('/')[0]} at {theirs[:12]}"
    if c.get("upstream_file"):
        return f"{c['upstream_file']} from {res['source']} {res['branch']}"
    if c.get("origin"):
        return f"Mainline commit {c['sha'][:12]}, a fix for {c.get('fixes') or 'one of our patches'},"
    return f"Backport of {res['repo'].split('github.com/')[-1].removesuffix('.git')} {c['sha'][:12]} from {res['branch']}"


def open_or_update(result_file: str, log_url: str | None, push_url: str) -> str:
    """Rolling PR plus the status issue. A missing result file means the run crashed before writing it."""
    from . import status

    path = Path(result_file)
    if not path.exists():
        fam, tgt = os.environ.get("QLP_FAMILY", ""), os.environ.get("QLP_TARGET", "")
        if fam and tgt:
            status.update({"family": fam, "target": tgt, "crashed": "no result was written, see the log"}, log_url, None)
        return ""
    res = json.loads(path.read_text())
    if res.get("crashed"):
        status.update(res, log_url, None)
        return ""
    pr = ""
    try:
        pr = _pull_request(res, log_url, push_url)
    finally:  # the status issue is written even when the PR step fails
        status.update(res, log_url, pr or None)
    return pr


def _pull_request(res: dict, log_url: str | None, push_url: str) -> str:
    fam, tgt = res["family"], res["target"]
    picked = [c for c in res["candidates"] if c["status"] == "picked"]
    branch = f"bot/{fam}-{tgt}"
    archive = target_dir(fam, tgt) / "archive"
    existing = _gh("pr", "list", "--head", branch, "--state", "open", "--json", "number", "--jq", ".[0].number")

    if not picked:
        if existing:  # upstream dropped the commits or they all landed: an old proposal would only mislead
            _gh("pr", "close", existing, "--delete-branch", "--comment",
                "Nothing is left to propose for this series, the status issue lists what needs a look.")
            log.ok(f"closed #{existing}, nothing left to propose")
        else:
            log.ok("nothing new to propose")
        return ""
    extra = [REPO_ROOT / f for f in res.get("extra_files", [])]
    files = [REPO_ROOT / c["overlay"] if c.get("overlay") else archive / c["patch_file"] for c in picked]
    _on_latest_main(branch, push_url, files + extra)
    commits = 0
    for c, f in zip(picked, files):
        _git("add", str(f.relative_to(REPO_ROOT)))
        if _staged():  # already on main when the previous PR merged during this run
            _git("commit", "-q", "-m", c["subject"], "-m", f"{_origin(res, c)} into the {fam} {tgt} series.", "--trailer", SOB)
            commits += 1
    for f in extra:
        rel = str(f.relative_to(REPO_ROOT))
        _git("add", rel)
        if _staged():
            msg = (f"decisions/{fam}: record the /skip and /take comments" if rel.startswith("decisions/")
                   else f"families/{fam}: record the upstream versions of followed files")
            _git("commit", "-q", "-m", msg, "--trailer", SOB)
            commits += 1
    if not commits:
        log.ok("every proposed patch is already on main")
        if existing:
            _gh("pr", "close", existing, "--delete-branch", "--comment", "Everything here is already on main.")
        return ""

    from .docs import update_readme

    if update_readme():
        _git("add", "README.md")
        if _staged():
            _git("commit", "-q", "-m", "README: refresh the board table", "--trailer", SOB)

    remote = f"refs/remotes/origin/{branch}"
    subprocess.run(["git", "fetch", "-q", push_url, f"+refs/heads/{branch}:{remote}"], cwd=REPO_ROOT, capture_output=True)
    same = subprocess.run(["git", "diff", "--quiet", remote, "HEAD", "--", "families"], cwd=REPO_ROOT).returncode == 0

    text = body(res, log_url)
    for i in prose.lint(text):
        log.warn(f"PR body: {i}")
    if not (same and existing):
        log.info(f"pushing {branch} on main {_git('rev-parse', '--short', 'refs/remotes/origin/main')}")
        _git("push", "-q", "--force", push_url, f"HEAD:refs/heads/{branch}")
    states = set()
    if any(c["status"] in ("conflict", "maybe") for c in res["candidates"]):
        states.add("needs-human")
    if any(c.get("ai") for c in picked):
        states.add("ai-picked")
    if any(c["status"] == "pending" for c in res["candidates"]):
        states.add("deferred")
    if any(c.get("fixes") for c in picked):
        states.add("fixes")
    risks = [(c.get("ai") or {}).get("risk") for c in picked]
    risk = next((r for r in ("high", "medium", "low") if r in risks), None)
    labels = labels_for("backport", fam, tgt, {res["source"]}, states, risk)
    noun = "patch" if any(c.get("url") for c in picked) else "commit"
    plural = "" if len(picked) == 1 else ("es" if noun == "patch" else "s")
    title = f"{fam}/{tgt}: backport {len(picked)} {noun}{plural} from {res['source']} {res['branch']}"
    body_file = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / f"pr-{fam}-{tgt}.md"
    body_file.write_text(text)
    if existing:  # body and labels follow the run even when the patches did not change
        have = set(_gh("pr", "view", existing, "--json", "labels", "--jq", ".labels[].name").splitlines())
        stale = [l for l in MANAGED & have if l not in labels]
        _gh("pr", "edit", existing, "--title", title, "--body-file", str(body_file),
            *sum((["--add-label", l] for l in labels), []), *sum((["--remove-label", l] for l in stale), []))
        log.ok(f"#{existing} {'body refreshed' if same else 'updated'}")
        return existing
    url = _gh("pr", "create", "--head", branch, "--base", "main", "--title", title, "--body-file", str(body_file),
              *sum((["--label", l] for l in labels), []))
    log.ok(f"opened {url}")
    return url


def _staged() -> bool:
    return subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO_ROOT).returncode != 0
