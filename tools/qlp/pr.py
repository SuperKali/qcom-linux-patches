"""Turn a track result into pull requests, one per group of picks: one commit per patch, a short body, labels."""

from __future__ import annotations

import json
import re
import os
import subprocess
from pathlib import Path

from . import log, prose
from .labels import definitions, labels_for
from .layout import REPO_ROOT, target_dir

SOB = "Signed-off-by: SuperKali <hello@superkali.me>"


def _esc(text: str) -> str:
    """Table-safe and mention-safe: no pipes, no @handles, no raw HTML."""
    return text.replace("|", "\\|").replace("@", "&#64;").replace("<", "&lt;").replace(">", "&gt;")


def _link(repo: str, sha: str) -> str:
    base = repo.removesuffix(".git")
    return f"[`{sha[:12]}`]({base}/commit/{sha})" if base.startswith("https://github.com/") else f"`{sha[:12]}`"


def _n(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def _file(c: dict, archive: Path) -> Path:
    """What a pick changes in this repo: an overlay, the kernel.config, or a patch file."""
    repo_path = c.get("overlay") or c.get("config_file")
    return REPO_ROOT / repo_path if repo_path else archive / c["patch_file"]


def _picks(res: dict, g: dict) -> list[dict]:
    by = {c["sha"]: c for c in res["candidates"]}
    return [by[s] for s in g["shas"] if s in by]


def refs(c: dict) -> str:
    """What /skip understands for this pick: the upstream file for file sources, the commit otherwise."""
    return c.get("upstream_file") or (c.get("overlay") or "").rsplit("/", 1)[-1] or c["sha"][:12]


def body(res: dict, g: dict, log_url: str | None) -> str:
    """The pull request of one group: why and what first, then the patches, the review and how to answer."""
    picks = _picks(res, g)

    def link(c: dict) -> str:  # patch-dir sources have local shas, link the file upstream instead
        if c.get("url"):
            name = c.get("upstream_file") or ((c.get("follows") or "").split(":") + ["", ""])[1] or res["source"]
            return f"[{_esc(name)}]({c['url']})"
        return _link(c.get("origin") or res["repo"], c["sha"])

    out = [_esc(g.get("text") or "No description, see the commits below.")]
    if g.get("test"):
        out += ["", f"**Test on the board:** {_esc(g['test'])}"]
    fixes = sorted({c["fixes"] for c in picks if c.get("fixes")})
    if fixes:
        out += ["", f"Fixes our {', '.join(f'`{f}`' for f in fixes)}."]
    out += ["", "| Patch | Upstream | Subject | Risk |", "|:--|:--|:--|:--|"]
    for c in picks:
        name = c["patch_file"] or (c.get("overlay") or "").rsplit("/", 1)[-1]
        if c.get("config_file"):
            name = "kernel.config: " + ", ".join(f"CONFIG_{k}={v}" for k, v in c.get("kconfig", {}).items())
        out.append(f"| `{name}` | {link(c)} | {_esc(c['subject'])} | {(c.get('ai') or {}).get('risk', '-')} |")
    notes = [c for c in picks if c.get("review") and c["review"]["verdict"] != "ok"]
    if notes:
        out += ["", "**AI review**", "", "| Patch | Verdict | Notes |", "|:--|:--|:--|"]
        out += [f"| `{c['patch_file']}` | {c['review']['verdict']} | {_esc(' '.join(c['review']['notes']))} |" for c in notes]
    elif any(c.get("review") for c in picks):
        out += ["", "The AI review found nothing to flag."]
    by = "the AI from the commits, check it against the diff" if g.get("described_by") == "ai" else "the bot from the assessment"
    out += ["", f"Description written by {by}. Comment `/skip <sha or file> [reason]` to drop one patch for good, "
            "or close this pull request to skip all of it. Nothing is merged without review."]
    if log_url:
        out += ["", f"Full log: {log_url}"]
    out += ["", f"<!-- qlp-group {g['id']} refs={','.join(refs(c) for c in picks)} -->"]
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


def _snapshot(files: list[Path]) -> dict[Path, bytes]:
    return {f: f.read_bytes() for f in files if f.exists()}


def _from_main(branch: str, push_url: str, write: dict[Path, bytes]) -> None:
    """Start the bot branch from main as it is now, not from the commit this run checked out.

    main may move during a long run. A branch built on the old commit differs from main in files the
    bot must not touch, such as workflows, and GitHub refuses the push from an app without that permission.
    """
    if os.environ.get("CI") != "true":
        raise RuntimeError("qlp pr resets the checkout to main and only runs in CI")
    _git("reset", "-q", "--hard")
    _git("clean", "-q", "-fd", "--", "families", "decisions")
    _git("switch", "-q", "-C", branch, "refs/remotes/origin/main")
    for f, data in write.items():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)


def _gh(*args: str) -> str:
    r = subprocess.run(["gh", *args], cwd=REPO_ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])}: {r.stderr.strip()}")
    return r.stdout.strip()


MANAGED = {"needs-human", "ai-picked", "deferred", "fixes", "risk: high", "risk: medium", "risk: low"}
CAP = 10   # open pull requests per family and target, the rest waits in the status issue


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


def open_or_update(result_file: str, log_url: str | None, push_url: str) -> list[str]:
    """Pull requests plus the status issue. A missing result file means the run crashed before writing it."""
    from . import status

    path = Path(result_file)
    if not path.exists():
        fam, tgt = os.environ.get("QLP_FAMILY", ""), os.environ.get("QLP_TARGET", "")
        if fam and tgt:
            status.update({"family": fam, "target": tgt, "crashed": "no result was written, see the log"}, log_url, [])
        return []
    res = json.loads(path.read_text())
    if res.get("crashed"):
        status.update(res, log_url, [])
        return []
    prs: list[str] = []
    try:
        prs = _pull_requests(res, log_url, push_url)
    finally:  # the status issue is written even when the PR step fails
        status.update(res, log_url, prs)
    return prs


def groups_of(res: dict) -> list[dict]:
    """The groups of the run, fixes first. Results without groups (vendor mode, old runs) make one."""
    picked = [c for c in res["candidates"] if c["status"] == "picked"]
    have = res.get("groups") or ([{"id": "series", "key": "all", "shas": [c["sha"] for c in picked],
                                   "title": f"backport {_n(len(picked), 'patch', 'patches')} from {res['source']} {res['branch']}",
                                   "text": "", "test": "", "risk": "", "described_by": "rules"}] if picked else [])
    by = {c["sha"]: c for c in picked}
    groups = [{**g, "shas": [s for s in g["shas"] if s in by]} for g in have]
    groups = [g for g in groups if g["shas"]]
    return sorted(groups, key=lambda g: not any(by[s].get("fixes") for s in g["shas"]))


def _open(fam: str, tgt: str) -> dict[str, dict]:
    rows = json.loads(_gh("pr", "list", "--state", "open", "--limit", "200", "--json", "number,headRefName,labels") or "[]")
    mine = f"bot/{fam}-{tgt}"
    return {r["headRefName"]: r for r in rows if r["headRefName"] == mine or r["headRefName"].startswith(mine + "/")}


_LABELS: set[str] = set()


def _ensure(names: list[str]) -> None:
    """Create the labels a pull request needs when the repository does not have them yet."""
    if not _LABELS:
        _LABELS.update(_gh("label", "list", "--limit", "300", "--json", "name", "--jq", ".[].name").splitlines() or [""])
    known = definitions()
    for n in names:
        if n not in _LABELS:
            _gh("label", "create", n, "--color", known[n][0], "--description", known[n][1], "--force")
            _LABELS.add(n)


def _close(num: int | str, comment: str) -> None:
    _ensure(["superseded"])
    _gh("pr", "edit", str(num), "--add-label", "superseded")
    _gh("pr", "close", str(num), "--delete-branch", "--comment", comment)


def _pull_requests(res: dict, log_url: str | None, push_url: str) -> list[str]:
    fam, tgt = res["family"], res["target"]
    prefix = f"bot/{fam}-{tgt}/"
    archive = target_dir(fam, tgt) / "archive"
    groups = groups_of(res)
    picked = {c["sha"]: c for c in res["candidates"] if c["status"] == "picked"}
    files = {s: _file(c, archive) for s, c in picked.items()}
    extra = [REPO_ROOT / f for f in res.get("extra_files", [])]
    saved = _snapshot([*files.values(), *extra])
    _git("fetch", "-q", push_url, "+refs/heads/main:refs/remotes/origin/main")
    open_now = _open(fam, tgt)

    old = open_now.pop(f"bot/{fam}-{tgt}", None)
    if old:  # the single rolling pull request of earlier runs
        _close(old["number"], "Split into one pull request per series or topic, see the new ones.")
        log.ok(f"closed #{old['number']}, replaced by one pull request per topic")
    # a leftover branch with that name blocks every bot/<family>-<target>/<group> branch
    subprocess.run(["git", "push", "-q", push_url, "--delete", f"refs/heads/bot/{fam}-{tgt}"], cwd=REPO_ROOT, capture_output=True)

    urls: list[str] = []
    wanted = {prefix + g["id"] for g in groups}
    slots = CAP - sum(1 for b in open_now if b in wanted)
    res["waiting"] = []
    for g in groups:
        branch = prefix + g["id"]
        if branch not in open_now and slots <= 0:
            res["waiting"].append(g["title"])
            continue
        mine = {files[s]: saved[files[s]] for s in g["shas"] if files[s] in saved}
        if g["key"] == "sync":  # the followed versions go with the files they describe
            mine.update({f: saved[f] for f in extra if f in saved and f.name == "sources.lock.yaml"})
        url = _one(res, g, branch, mine, open_now.get(branch), log_url, push_url)
        if url:
            urls.append(url)
            slots -= branch not in open_now
    for branch, pr in open_now.items():
        if branch in wanted or branch == prefix + "housekeeping":
            continue
        _close(pr["number"], "Nothing is left to propose here: it landed on main, upstream dropped it, or it moved to "
               "another pull request. The status issue lists what needs a look.")
        log.ok(f"closed #{pr['number']}, {branch.removeprefix(prefix)} is no longer proposed")
    house = {f: saved[f] for f in extra if f in saved and f.name != "sources.lock.yaml"}
    url = _housekeeping(res, prefix + "housekeeping", house, open_now.get(prefix + "housekeeping"), push_url)
    if url:
        urls.append(url)
    if not urls:
        log.ok("nothing new to propose")
    return urls


def _push(branch: str, push_url: str, existing: dict | None) -> bool:
    """Push when what the branch adds to main changed. A branch that is only behind main is left alone,
    so a merge elsewhere does not restart the checks of every open pull request."""
    remote = f"refs/remotes/origin/{branch}"
    subprocess.run(["git", "fetch", "-q", push_url, f"+refs/heads/{branch}:{remote}"], cwd=REPO_ROOT, capture_output=True)
    theirs = subprocess.run(["git", "diff", f"refs/remotes/origin/main...{remote}"], cwd=REPO_ROOT, capture_output=True, text=True)
    ours = _git("diff", "refs/remotes/origin/main", "HEAD")
    if existing and theirs.returncode == 0 and theirs.stdout.strip() == ours:
        return False
    log.info(f"pushing {branch} on main {_git('rev-parse', '--short', 'refs/remotes/origin/main')}")
    _git("push", "-q", "--force", push_url, f"HEAD:refs/heads/{branch}")
    return True


def _publish(branch: str, title: str, text: str, labels: list[str], existing: dict | None, changed: bool) -> str:
    fam_tgt = branch.split("/")[1]
    body_file = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / f"pr-{fam_tgt}-{branch.rsplit('/', 1)[-1]}.md"
    body_file.write_text(text)
    for i in prose.lint(text):
        log.warn(f"PR body {branch}: {i}")
    _ensure(labels)
    if existing:  # body and labels follow the run even when the patches did not change
        num = str(existing["number"])
        have = {l["name"] for l in existing.get("labels", [])}
        stale = [l for l in MANAGED & have if l not in labels]
        _gh("pr", "edit", num, "--title", title, "--body-file", str(body_file),
            *sum((["--add-label", l] for l in labels), []), *sum((["--remove-label", l] for l in stale), []))
        log.ok(f"#{num} {'updated' if changed else 'body refreshed'}")
        return f"#{num} {title}"
    url = _gh("pr", "create", "--head", branch, "--base", "main", "--title", title, "--body-file", str(body_file),
              *sum((["--label", l] for l in labels), []))
    log.ok(f"opened {url}")
    return f"#{url.rstrip('/').rsplit('/', 1)[-1]} {title}"


def _one(res: dict, g: dict, branch: str, write: dict[Path, bytes], existing: dict | None, log_url: str | None,
         push_url: str) -> str:
    fam, tgt = res["family"], res["target"]
    picks = _picks(res, g)
    _from_main(branch, push_url, write)
    archive = target_dir(fam, tgt) / "archive"
    commits = 0
    for c in [c for c in picks if not c.get("config_file")]:
        f = _file(c, archive)
        _git("add", str(f.relative_to(REPO_ROOT)))
        if _staged():  # already on main when an earlier pull request merged during this run
            _git("commit", "-q", "-m", c["subject"], "-m", f"{_origin(res, c)} into the {fam} {tgt} series.", "--trailer", SOB)
            commits += 1
    conf = [c for c in picks if c.get("config_file")]
    if conf:  # one commit, every config pick edits the same file
        _git("add", conf[0]["config_file"])
        if _staged():
            opts = ", ".join(f"CONFIG_{k}" for c in conf for k in c["kconfig"])
            src = ", ".join(f"{c['sha'][:12]} ({c['subject']})" for c in conf)
            _git("commit", "-q", "-m", f"families/{fam}: enable {opts} in the {tgt} config",
                 "-m", f"From {res['source']} {src}. Armbian builds from kernel.config, not from the defconfig.", "--trailer", SOB)
            commits += 1
    for f in write:
        if f.name == "sources.lock.yaml":
            _git("add", str(f.relative_to(REPO_ROOT)))
            if _staged():
                _git("commit", "-q", "-m", f"families/{fam}: record the upstream versions of followed files", "--trailer", SOB)
    if not commits:
        log.ok(f"{g['id']}: already on main")
        if existing:
            _close(existing["number"], "Everything here is already on main.")
        return ""
    changed = _push(branch, push_url, existing)
    states = set()
    if any(c.get("ai") for c in picks):
        states.add("ai-picked")
    if any(c.get("fixes") for c in picks):
        states.add("fixes")
    if any(c.get("review", {}).get("verdict") == "concern" for c in picks):
        states.add("needs-human")
    risk = g.get("risk") or next((r for r in ("high", "medium", "low") if r in [(c.get("ai") or {}).get("risk") for c in picks]), None)
    kind = "overlay" if all(c.get("overlay") for c in picks) else "backport"
    labels = labels_for(kind, fam, tgt, {res["source"]}, states, risk or None)
    title = f"{fam}/{tgt}: {g['title']}"
    return _publish(branch, title, body(res, g, log_url), labels, existing, changed)


def _housekeeping(res: dict, branch: str, write: dict[Path, bytes], existing: dict | None, push_url: str) -> str:
    """Decisions from comments and closed pull requests, and the README table, in a pull request of their own."""
    fam, tgt = res["family"], res["target"]
    from .docs import update_readme

    _from_main(branch, push_url, write)
    commits = 0
    for f in write:
        _git("add", str(f.relative_to(REPO_ROOT)))
        if _staged():
            _git("commit", "-q", "-m", f"decisions/{fam}: record the maintainer decisions", "--trailer", SOB)
            commits += 1
    if update_readme():
        _git("add", "README.md")
        if _staged():
            _git("commit", "-q", "-m", "README: refresh the board table", "--trailer", SOB)
            commits += 1
    if not commits:
        if existing:
            _close(existing["number"], "Nothing left to record, main is up to date.")
        return ""
    changed = _push(branch, push_url, existing)
    text = (f"Decisions taken on the {fam} {tgt} pull requests, from `/skip` and `/take` comments and from pull requests "
            "closed without merging, plus the README board table when it changed. Merge it to keep them, edit the file "
            "to change one.\n")
    return _publish(branch, f"{fam}/{tgt}: record maintainer decisions", text,
                    labels_for("housekeeping", fam, tgt, set()), existing, changed)


def _staged() -> bool:
    return subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=REPO_ROOT).returncode != 0
