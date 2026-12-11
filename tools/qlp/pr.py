"""Turn a track result into pull requests, one per group of picks: one commit per patch, a short body, labels."""

from __future__ import annotations

import json
import re
import os
import subprocess
import time
from pathlib import Path

from . import log, prose
from .model import CONFLICTS, SCHEMA
from .commands import GROUP
from .publish import bodies, branches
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


def brief(notes: list[str], limit: int = 160) -> str:
    """First sentence of the first note, one line, the rest stays in the log."""
    if not notes:
        return "-"
    first = re.split(r"(?<=[.;])\s", notes[0].strip(), maxsplit=1)[0]
    if len(first) > limit:
        first = first[:limit].rsplit(" ", 1)[0] + " ..."
    more = len(notes) - 1
    return first + (f" (+{more} more in the log)" if more else " (more in the log)" if first != notes[0].strip() else "")


def whole_sentences(text: str, clip: int = 450) -> str:
    """Drop a sentence cut by the length clip of the description."""
    text = text.strip()
    if len(text) < clip - 10 or text[-1] in ".?!)`":
        return text
    cut = max(text.rfind(". "), text.rfind(".\n"))
    return text[:cut + 1] if cut > 0 else text


def body(res: dict, g: dict, log_url: str | None) -> str:
    """The pull request of one group: why and what first, then the patches, the review and how to answer."""
    picks = _picks(res, g)

    def link(c: dict) -> str:  # patch-dir sources have local shas, link the file upstream instead
        if c.get("url"):
            name = c.get("upstream_file") or ((c.get("follows") or "").split(":") + ["", ""])[1] or res["source"]
            return f"[{_esc(name)}]({c['url']})"
        return _link(c.get("origin") or res["repo"], c["sha"])

    out = [_esc(whole_sentences(g.get("text") or "") or "See the commit messages below.")]
    if g.get("test"):
        out += ["", f"**Test on the board:** {_esc(g['test'])}"]
    fixes = sorted({c["fixes"] for c in picks if c.get("fixes")})
    if fixes:
        out += ["", f"Fixes our {', '.join(f'`{f}`' for f in fixes)}."]
    out += ["", "| Patch | Upstream | Subject |", "|:--|:--|:--|"]
    for c in picks:
        name = c["patch_file"] or (c.get("overlay") or "").rsplit("/", 1)[-1]
        if c.get("config_file"):
            name = "kernel.config: " + ", ".join(f"CONFIG_{k}={v}" for k, v in c.get("kconfig", {}).items())
        out.append(f"| `{name}` | {link(c)} | {_esc(c['subject'])} |")
    notes = [c for c in picks if c.get("review") and c["review"]["verdict"] != "ok"]
    if notes:
        out += ["", "**AI review**", "", "| Patch | Verdict | Note |", "|:--|:--|:--|"]
        out += [f"| `{c['patch_file']}` | {c['review']['verdict']} | {_esc(brief(c['review']['notes']))} |" for c in notes]
    if g.get("described_by") == "ai":
        out += ["", "Description written by the AI, check it against the diff."]
    out += ["", "Comment `/skip <sha or file> [reason]` to drop a patch for good. Closing this pull request skips all of them."]
    if log_url:
        out += ["", f"Full log: {log_url}"]
    out += ["", f"<!-- qlp-group {g['id']} refs={','.join(refs(c) for c in picks)} -->"]
    return "\n".join(out) + "\n"


_hide = log.hide
ROW = re.compile(r"^\| `([^`]+\.patch)` \|.*\|$", re.M)
_git = branches.git
_staged = branches.staged


def _snapshot(files: list[Path]) -> dict[Path, bytes]:
    return {f: f.read_bytes() for f in files if f.exists()}


def _from_main(branch: str, push_url: str, write: dict[Path, bytes]) -> None:
    branches.start(branch, write)


TRANSIENT = re.compile(r"Something went wrong|HTTP 5\d\d|timed? ?out|connection reset|unexpected EOF", re.I)
EXISTS = re.compile(r"already exists:?\s*(https://\S+)")


def _gh(*args: str, tries: int = 3, wait: float = 20) -> str:
    """gh, asked again when GitHub answers with a passing server error. A create the server finished before the
    error gives the existing pull request on the next try."""
    for n in range(tries):
        r = subprocess.run(["gh", *args], cwd=REPO_ROOT, capture_output=True, text=True)
        if r.returncode == 0:
            return r.stdout.strip()
        err = r.stderr.strip()
        if n and args[:2] == ("pr", "create") and (m := EXISTS.search(err)):
            return m.group(1)
        if not TRANSIENT.search(err) or n + 1 == tries:
            break
        log.warn(f"gh {' '.join(args[:2])}: {err.splitlines()[0] if err else 'failed'}, trying again")
        time.sleep(wait * (n + 1))
    raise RuntimeError(f"gh {' '.join(args[:2])}: {err}")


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
        return f"Mainline fix {c['sha'][:12]} for {c.get('fixes') or 'one of our patches'}"
    return f"From {res['repo'].split('github.com/')[-1].removesuffix('.git')} {c['sha'][:12]} on {res['branch']}"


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
    if not res.get("crashed") and res.get("schema") != SCHEMA:  # written by another qlp version, its statuses may differ
        res = {"family": res.get("family", ""), "target": res.get("target", ""),
               "crashed": f"the result has schema {res.get('schema')}, this qlp reads schema {SCHEMA}"}
    if res.get("crashed"):
        status.update(res, log_url, [])
        return []
    prs: list[str] = []
    try:
        prs = _pull_requests(res, log_url, push_url)
    finally:  # the status issue is written even when the PR step fails
        status.update(res, log_url, prs)
    if res.get("pr_failed"):  # the step still fails, after the others went out
        raise RuntimeError(f"GitHub refused {len(res['pr_failed'])} pull requests: {', '.join(res['pr_failed'])}")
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
    """Open pull requests the bot opened for this target, by branch. A branch name alone is not enough: anyone can
    open a pull request from a branch called bot/..."""
    rows = json.loads(_gh("pr", "list", "--state", "open", "--limit", "200", "--json",
                          "number,title,headRefName,labels,isDraft,body,author") or "[]")
    mine = f"bot/{fam}-{tgt}"
    return {r["headRefName"]: r for r in rows if (r["headRefName"] == mine or r["headRefName"].startswith(mine + "/"))
            and (r.get("author") or {}).get("is_bot")}


def _open_branch(branch: str) -> dict | None:
    """The open bot pull request of one branch, or None."""
    rows = json.loads(_gh("pr", "list", "--head", branch, "--state", "open", "--json",
                          "number,title,labels,isDraft,body,author") or "[]")
    return next((r for r in rows if (r.get("author") or {}).get("is_bot")), None)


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
    branches.fetch_main(push_url)
    open_now = _open(fam, tgt)
    urls: list[str] = []
    wanted = {prefix + g["id"] for g in groups}
    slots = CAP - sum(1 for b in open_now if b in wanted)
    res["waiting"] = []
    failed: list[str] = []
    waiting: set[str] = set()  # patches of groups held back by the cap
    for g in groups:
        branch = prefix + g["id"]
        if branch not in open_now and slots <= 0:
            res["waiting"].append(g["title"])
            waiting.update(g["shas"])
            continue
        mine = {files[s]: saved[files[s]] for s in g["shas"] if files[s] in saved}
        if g["key"] == "sync":  # the followed versions go with the files they describe
            mine.update({f: saved[f] for f in extra if f in saved and f.name == "sources.lock.yaml"})
        try:
            url = _one(res, g, branch, mine, open_now.get(branch), log_url, push_url)
        except RuntimeError as e:  # one pull request GitHub refused must not hold back the others
            log.error(f"{branch.removeprefix(prefix)}: {e}")
            failed.append(branch)
            continue
        if url:
            urls.append(url)
            slots -= branch not in open_now
    url = _bump(res, prefix + "bump", open_now.get(prefix + "bump"), push_url, log_url)
    if url:
        urls.append(url)
    for branch, pr in open_now.items():
        if branch in wanted or branch in (prefix + "housekeeping", prefix + "bump"):
            continue
        why = close_reason(pr, res, waiting)
        if why and failed:  # its patches may have been meant for a pull request GitHub refused
            log.info(f"#{pr['number']} {branch.removeprefix(prefix)} kept open, a pull request failed in this run")
            continue
        if why and branches.fetch(branch, push_url) and branches.people(branch):
            why = None  # someone works on it, the decision is theirs
        if why:
            _close(pr["number"], why)
            log.ok(f"closed #{pr['number']}, {branch.removeprefix(prefix)}: {why}")
        else:
            log.info(f"#{pr['number']} {branch.removeprefix(prefix)} is not in this run's groups, kept open")
    house = {f: saved[f] for f in extra if f in saved and f.name != "sources.lock.yaml"}
    url = _housekeeping(res, prefix + "housekeeping", house, open_now.get(prefix + "housekeeping"), push_url)
    if url:
        urls.append(url)
    res["pr_failed"] = failed
    if not urls:
        log.ok("nothing new to propose")
    return urls


WAITING = {"pending", "maybe", "assess"} | CONFLICTS


def close_reason(pr: dict, res: dict, waiting: set[str] = frozenset()) -> str | None:
    """Why a pull request this run did not produce can go, or None to keep it: its patches may only be waiting for
    the AI, the run limit or a build, and closing it would lose the review. Patches that moved to a group the cap
    holds back keep their pull request until that group gets its own."""
    m = GROUP.search(pr.get("body") or "")
    refs = [r for r in (m.group(1).split(",") if m else []) if r]
    if not refs:
        return None
    cands = res.get("candidates", [])

    def status(ref: str) -> str:
        c = next((c for c in cands if c["sha"].startswith(ref) or ref in (c.get("upstream_file"), (c.get("overlay") or "").rsplit("/", 1)[-1])), None)
        return c["status"] if c else "gone"

    seen = [status(r) for r in refs]
    if any(x in WAITING for x in seen):
        return None
    if all(x == "carried" for x in seen):
        return "Landed on main."
    if all(x in ("ignored", "skipped") for x in seen):
        return "Its patches are skipped now, by a decision or by the assessment."
    if all(x == "gone" for x in seen):
        return "Upstream no longer has these commits."
    if "picked" in seen:
        if any(s.startswith(r) for r in refs for s in waiting):
            return None
        return "Its patches moved to another pull request."
    return "Nothing left to propose: part landed on main, the rest is skipped or gone upstream."


def _push(branch: str, push_url: str, existing: dict | None) -> bool:
    """True when the branch was pushed. For callers that do not handle a held branch themselves."""
    return branches.push(branch, push_url, bool(existing))[0] == "pushed"


def _held(branch: str, existing: dict | None, who: list[str], proposal: str, what: str) -> str:
    """People committed to the branch: leave it, and say once per new proposal what the bot would change."""
    if not existing:
        log.info(f"{branch} has commits from {', '.join(who)} and no open pull request, left alone")
        return ""
    num, body = str(existing["number"]), existing.get("body") or ""
    if bodies.state_of(body).get("proposal") != proposal:
        _gh("pr", "comment", num, "--body", f"The bot has a newer version of this pull request: {what}. It leaves the branch "
            f"alone because it carries commits from {', '.join(who)}. Rebase it on main and bring in what you need, or "
            "close it and the next run opens a fresh one.")
        _edit_body(num, bodies.with_state(body, proposal=proposal))
        log.ok(f"#{num} held for {', '.join(who)}, told what changed")
    else:
        log.ok(f"#{num} held for {', '.join(who)}")
    return f"#{num} {existing.get('title', '')}"


def _edit_body(num: str, text: str) -> None:
    f = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / f"pr-body-{num}.md"
    f.write_text(text)
    _gh("pr", "edit", num, "--body-file", str(f))


def _publish(branch: str, title: str, text: str, labels: list[str], existing: dict | None, changed: bool, draft: bool = False,
             proposal: str = "") -> str:
    """Create the pull request, or update the bot block of its text. A title or draft state a person changed stays,
    and only labels the bot added itself are taken off."""
    for i in prose.lint(text):
        log.warn(f"PR body {branch}: {i}")
    _ensure(labels)
    state = {"title": title, "labels": sorted(labels), "draft": draft, "proposal": proposal}
    body_file = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / f"pr-{branch.replace('/', '-')}.md"
    if existing:
        num, old = str(existing["number"]), existing.get("body") or ""
        prev = bodies.state_of(old)
        have = {l["name"] for l in existing.get("labels", [])}
        ours_before = set(prev["labels"]) if prev else MANAGED & have
        add = [l for l in labels if l not in have and l not in ours_before]
        stale = [l for l in ours_before & have if l not in labels]
        body_file.write_text(bodies.merge(old, text, state))
        args = ["--body-file", str(body_file)]
        if not prev or existing.get("title") == prev.get("title"):
            args += ["--title", title]
        _gh("pr", "edit", num, *args, *sum((["--add-label", l] for l in add), []), *sum((["--remove-label", l] for l in stale), []))
        if (not prev or prev.get("draft") != draft) and draft != bool(existing.get("isDraft")):
            _gh("pr", "ready", num, *(["--undo"] if draft else []))
        log.ok(f"#{num} {'updated' if changed else 'text refreshed'}")
        return f"#{num} {title}"
    body_file.write_text(bodies.merge(None, text, state))
    url = _gh("pr", "create", "--head", branch, "--base", "main", "--title", title, "--body-file", str(body_file),
              *(["--draft"] if draft else []), *sum((["--label", l] for l in labels), []))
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
            _git("commit", "-q", "-m", c["subject"], "-m", f"{_origin(res, c)}.", "--trailer", SOB)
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
            _close(existing["number"], "Already on main.")
        return ""
    proposal = branches.proposal()
    result, who = branches.push(branch, push_url, bool(existing))
    if result == "held":
        return _held(branch, existing, who, proposal, f"{_n(len(picks), 'patch', 'patches')} as of {res['branch']}")
    changed = result == "pushed"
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
    return _publish(branch, title, body(res, g, log_url), labels, existing, changed, proposal=proposal)


def bump_body(res: dict, log_url: str | None) -> str:
    b, fam, tgt = res["bump"], res["family"], res["target"]
    old, new = b["base"].partition(":")[2], b["to"]
    n = lambda k: len(b[k])  # noqa: E731
    refresh = b.get("kind") == "refresh"
    lead = f"Refreshes {tgt} for {b['ref'].partition(':')[2]}, now at {new}." if refresh else f"Moves {tgt} from {old} to {new}."
    did = [f"{_n(n('drop'), 'patch is', 'patches are')} dropped because the release carries {'it' if n('drop') == 1 else 'them'}"
           if n('drop') else "",
           f"{_n(n('refresh'), 'patch that applied with fuzz is', 'patches that applied with fuzz are')} refreshed" if n('refresh') else "",
           f"{_n(n('resolved'), 'patch is', 'patches are')} rebased" if n('resolved') else ""]
    did = [d for d in did if d]
    said = (", ".join(did[:-1]) + " and " + did[-1]) if len(did) > 1 else "".join(did)
    out = [f"{lead} {said[0].upper() + said[1:]}." if said else lead, ""]
    out += ["KERNELBRANCH stays as it is, only patches change."] if refresh else \
        [f"When exporting, set `KERNELBRANCH=\"tag:{new}\"` for {tgt} in the Armbian family conf of {fam}."]
    if b["manual"]:
        out += ["", f"{_n(n('manual'), 'patch still fails', 'patches still fail')} on {new} and "
                f"{'needs' if n('manual') == 1 else 'need'} a hand, so this stays a draft:", ""]
        out += [f"- `{f}`: {_esc(why)}" for f, why in b["manual"].items()]
    if b["resolved"]:
        out += ["", "| Rebased | How | Confidence | Notes |", "|:--|:--|:--|:--|"]
        out += [r.get("row") or f"| `{f}` | {r['how']} | {r['confidence']} | {_esc(brief(r['notes']))} |"
                for f, r in b["resolved"].items()]
    gone: dict[str, list[str]] = {}
    for r in b.get("removed") or []:
        gone.setdefault(r["patch"], []).append(f"`{_esc(r['token'])}` (was in `{r['was']}`)")
    if gone:
        out += ["", f"{new} removed what {'this patch still uses' if len(gone) == 1 else 'these patches still use'}. "
                f"{'It applies' if len(gone) == 1 else 'They apply'} cleanly but may not work any more:", ""]
        out += [f"- `{f}`: {', '.join(items)}" for f, items in gone.items()]
    flagged = {f: r for f, r in (b.get("review") or {}).items() if r["verdict"] != "ok"}
    if b.get("review"):
        good = len(b["review"]) - len(flagged)
        out += ["", f"AI review of the refreshed and rebased patches against the release changes: {good} ok"
                + (f", {len(flagged)} to check:" if flagged else ".")]
        if flagged:
            out += [""] + [f"- `{f}`, {r['verdict']}: {_esc(brief(r.get('notes') or []))}" for f, r in flagged.items()]
    for key, title in (("drop", "Dropped"), ("refresh", "Refreshed")):
        if b[key]:
            out += ["", f"<details><summary>{title} ({n(key)})</summary>", ""] + [f"- `{f}`" for f in b[key]] + ["", "</details>"]
    if log_url:
        out += ["", f"Full log: {log_url}"]
    return "\n".join(out) + "\n"


def _bump(res: dict, branch: str, existing: dict | None, push_url: str, log_url: str | None) -> str:
    """The move to the newest stable release: drops, refreshed and rebased patches, and the new base in base.yaml."""
    import yaml

    from .importer import BASE_NAME, load_base

    fam, tgt, b = res["family"], res["target"], res.get("bump") or {}
    if not b or not (b["drop"] or b["refresh"] or b["resolved"] or b["manual"] or b.get("removed")):
        if existing:
            _close(existing["number"], "Already on the newest release.")
        return ""
    archive = target_dir(fam, tgt) / "archive"
    rows = {m.group(1): m.group(0) for m in ROW.finditer((existing or {}).get("body") or "")}
    for f, r in b["resolved"].items():  # a rebase reused from the branch keeps what the pull request said about it
        if r["how"] == "previous run" and f in rows:
            r["row"] = rows[f]
        elif r["how"] == "by hand":
            r["notes"] = [f"pushed to this branch by {r['by'].split(' <')[0]}"]
    _from_main(branch, push_url, {})
    new = b["to"]
    if b["drop"]:
        _git("rm", "-q", "--ignore-unmatch", *[str((archive / f).relative_to(REPO_ROOT)) for f in b["drop"]])
        if _staged():
            _git("commit", "-q", "-m", f"families/{fam}: drop the patches {new} already carries", "--trailer", SOB)
    rebased = {f: r for f, r in b["resolved"].items() if r["how"] != "by hand"}
    for key, items, msg in (("refresh", b["refresh"], f"families/{fam}: refresh the patches that apply with fuzz on {new}"),
                            ("resolved", rebased, f"families/{fam}: rebase {_n(len(rebased), 'patch', 'patches')} on {new}")):
        for f, v in items.items():
            (archive / f).write_text(v if isinstance(v, str) else v["text"])
            _git("add", str((archive / f).relative_to(REPO_ROOT)))
        if _staged():
            _git("commit", "-q", "-m", msg, "--trailer", SOB)
    for f, r in b["resolved"].items():  # a fix made by hand on the branch keeps its author, so the next run sees it again
        if r["how"] == "by hand":
            (archive / f).write_text(r["text"])
            _git("add", str((archive / f).relative_to(REPO_ROOT)))
            if _staged():
                _git("commit", "-q", f"--author={r['by']}", "-m", f"families/{fam}: rebase {f.split('-', 1)[0]} on {new} by hand",
                     "--trailer", SOB)
    path = REPO_ROOT / "families" / fam / BASE_NAME
    bases = {**load_base(fam), tgt: f"tag:{new}"}
    if b.get("kind") != "refresh":
        path.write_text("# Kernel base this repo moved to ahead of armbian/build, written by the bump pull requests.\n"
                        "# Set the same KERNELBRANCH in the Armbian family conf when exporting.\n"
                        + yaml.safe_dump(bases, sort_keys=True))
        _git("add", str(path.relative_to(REPO_ROOT)))
        if _staged():
            _git("commit", "-q", "-m", f"families/{fam}: move {tgt} to {new}", "--trailer", SOB)
    proposal = branches.proposal()
    result, who = branches.push(branch, push_url, bool(existing))
    if result == "held":
        return _held(branch, existing, who, proposal, f"the series rebuilt for {new}")
    changed = result == "pushed"
    flagged = any(r["verdict"] != "ok" for r in (b.get("review") or {}).values())
    states = {"needs-human"} if b["manual"] or flagged or b.get("removed") else set()
    if any(r["how"] == "AI" or "| AI |" in r.get("row", "") for r in b["resolved"].values()):
        states.add("ai-resolved")
    labels = labels_for("bump", fam, tgt, {"stable"}, states)
    title = f"{fam}/{tgt}: refresh the patches for {new}" if b.get("kind") == "refresh" else f"{fam}/{tgt}: move to {new}"
    return _publish(branch, title, bump_body(res, log_url), labels, existing, changed,
                    draft=bool(b["manual"]), proposal=proposal)


def _housekeeping(res: dict, branch: str, write: dict[Path, bytes], existing: dict | None, push_url: str) -> str:
    """Decisions from comments and closed pull requests, in a pull request of their own."""
    fam, tgt = res["family"], res["target"]
    _from_main(branch, push_url, write)
    for f in write:
        _git("add", str(f.relative_to(REPO_ROOT)))
    if not _staged():
        if existing:
            _close(existing["number"], "Nothing left to record.")
        return ""
    _git("commit", "-q", "-m", f"decisions/{fam}: record the maintainer decisions for {tgt}", "--trailer", SOB)
    proposal = branches.proposal()
    result, who = branches.push(branch, push_url, bool(existing))
    if result == "held":
        return _held(branch, existing, who, proposal, "new decisions")
    text = (f"Records the `/skip` and `/take` comments and the pull requests closed without merging on {fam} {tgt}. "
            f"To change a decision, edit `decisions/{fam}/{tgt}.yaml` on this branch: the bot leaves a branch alone "
            "once a person has committed to it.\n")
    return _publish(branch, f"{fam}/{tgt}: record maintainer decisions", text,
                    labels_for("housekeeping", fam, tgt, set()), existing, result == "pushed", proposal=proposal)
