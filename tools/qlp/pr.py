"""Turn a track result into the rolling pull request: one commit per patch, a short body, labels."""

from __future__ import annotations

import json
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


def body(res: dict, log_url: str | None) -> str:
    fam, tgt, branch = res["family"], res["target"], res["branch"]
    repo = res["repo"].split("github.com/")[-1].removesuffix(".git")
    picked = [c for c in res["candidates"] if c["status"] == "picked"]
    conflicts = [c for c in res["candidates"] if c["status"] == "conflict"]
    undecided = [c for c in res["candidates"] if c["status"] == "undecided"]
    out = [
        f"Commits from {repo} `{branch}` that the {fam} {tgt} series does not carry yet. "
        f"Each one is cherry-picked onto our series and kept as its own commit and patch file, so you can drop any of them.",
        "",
        "| Patch | Upstream | Subject | Why |",
        "|:--|:--|:--|:--|",
    ]
    out += [f"| `{c['patch_file']}` | {_link(res['repo'], c['sha'])} | {_esc(c['subject'])} | {_esc(c['reason'])} |" for c in picked]
    if conflicts:
        out += ["", f"<details><summary>{len(conflicts)} commits did not apply cleanly</summary>", "",
                "They conflict with our series, often because our base is older than the vendor branch. "
                "They come back on the next run, or after the base bump.", "",
                "| Upstream | Subject | Files |", "|:--|:--|:--|"]
        out += [f"| {_link(res['repo'], c['sha'])} | {_esc(c['subject'])} | {_esc(', '.join(c['conflicts']))} |" for c in conflicts]
        out += ["", "</details>"]
    if undecided:
        out += ["", f"<details><summary>{len(undecided)} commits are waiting for a decision</summary>", "",
                "They touch files outside the usual paths, or did not fit in this run. "
                "Add the ones worth carrying to the family paths, or skip them in "
                f"`decisions/{fam}.yaml`.", "",
                "| Upstream | Subject | Why |", "|:--|:--|:--|"]
        out += [f"| {_link(res['repo'], c['sha'])} | {_esc(c['subject'])} | {_esc(c['reason'])} |" for c in undecided[:SHOW]]
        if len(undecided) > SHOW:
            out.append(f"| | and {len(undecided) - SHOW} more in the full log | |")
        out += ["", "</details>"]
    out += ["", f"To skip a commit for good, list it in `decisions/{fam}.yaml`. Nothing here is merged without review."]
    if log_url:
        out += ["", f"Full log: {log_url}"]
    return "\n".join(out) + "\n"


def _git(*args: str, env: dict | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


def _gh(*args: str) -> str:
    r = subprocess.run(["gh", *args], cwd=REPO_ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])}: {r.stderr.strip()}")
    return r.stdout.strip()


def open_or_update(result_file: str, log_url: str | None, push_url: str) -> str:
    res = json.loads(Path(result_file).read_text())
    fam, tgt = res["family"], res["target"]
    picked = [c for c in res["candidates"] if c["status"] == "picked"]
    branch = f"bot/{fam}-{tgt}"
    archive = target_dir(fam, tgt) / "archive"

    if not picked:
        log.ok("nothing new to propose")
        return ""
    _git("switch", "-q", "-C", branch)
    for c in picked:
        _git("add", str((archive / c["patch_file"]).relative_to(REPO_ROOT)))
        _git("commit", "-q", "-m", c["subject"], "-m",
             f"Backport of {res['repo'].split('github.com/')[-1].removesuffix('.git')} {c['sha'][:12]} "
             f"from {res['branch']} into the {fam} {tgt} series.", "--trailer", SOB)

    from .docs import update_readme

    if update_readme():
        _git("add", "README.md")
        _git("commit", "-q", "-m", "README: refresh the board table", "--trailer", SOB)

    remote = f"refs/remotes/origin/{branch}"
    subprocess.run(["git", "fetch", "-q", push_url, f"+refs/heads/{branch}:{remote}"], cwd=REPO_ROOT, capture_output=True)
    same = subprocess.run(["git", "diff", "--quiet", remote, "HEAD", "--", "families", "README.md"], cwd=REPO_ROOT).returncode == 0
    existing = _gh("pr", "list", "--head", branch, "--state", "open", "--json", "number", "--jq", ".[0].number")
    if same and existing:
        log.ok(f"#{existing} already has these patches, nothing to push")
        return existing

    text = body(res, log_url)
    issues = [i for i in prose.lint(text)]
    for i in issues:
        log.warn(f"PR body: {i}")
    _git("push", "-q", "--force", push_url, f"HEAD:refs/heads/{branch}")
    conflicts = any(c["status"] == "conflict" for c in res["candidates"])
    labels = labels_for("backport", fam, tgt, {res["source"]}, {"needs-human"} if conflicts else set())
    title = f"{fam}/{tgt}: backport {len(picked)} commits from {res['source']} {res['branch']}"
    body_file = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / f"pr-{fam}-{tgt}.md"
    body_file.write_text(text)
    if existing:
        _gh("pr", "edit", existing, "--title", title, "--body-file", str(body_file), *sum((["--add-label", l] for l in labels), []))
        log.ok(f"updated #{existing}")
        return existing
    url = _gh("pr", "create", "--head", branch, "--base", "main", "--title", title, "--body-file", str(body_file),
              *sum((["--label", l] for l in labels), []))
    log.ok(f"opened {url}")
    return url
