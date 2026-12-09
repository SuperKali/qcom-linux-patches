"""Maintainer commands written as comments on the bot pull requests, read by the next run.

  /skip <sha, patch file or upstream file> [reason]   never propose it again
  /take <sha, patch file or upstream file> [reason]   propose it even if the AI was unsure or said skip

Closing a bot pull request without merging it skips every patch in it, the same as a /skip for each one.
Pull requests the bot closed itself carry the superseded label and do not count.

Only comments from the owner, members and collaborators count, and a closed pull request counts only when one of
the family owners closed it. The command becomes a rule in decisions/<family>/<target>.yaml, carried by the
housekeeping pull request, so it is kept once that is merged. The comment text is
data: only the command word and the reference are read, and the reason is stored as plain text.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from pathlib import Path

import yaml

from . import log
from .layout import REPO_ROOT

TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
GROUP = re.compile(r"<!-- qlp-group \S+ refs=([^ ]*) -->")
COMMAND = re.compile(r"^/(skip|take)\s+(\S+)(?:\s+(.{0,200}))?\s*$", re.M)


def _api(path: str) -> list | dict:
    headers = {"accept": "application/vnd.github+json", "user-agent": "qlp"}
    if os.environ.get("GH_TOKEN"):
        headers["authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
    with urllib.request.urlopen(urllib.request.Request(f"https://api.github.com/{path}", headers=headers), timeout=30) as r:
        return json.loads(r.read())


def ours(prs: list[dict], family: str, target: str) -> list[dict]:
    """Pull requests the bot opened for this target: the branch name and a bot author, anyone can name a branch bot/..."""
    head = f"bot/{family}-{target}"
    return [p for p in prs if (p["head"]["ref"] == head or p["head"]["ref"].startswith(head + "/"))
            and (p.get("user") or {}).get("type") == "Bot"]


def owners(family: str) -> list[str]:
    """GitHub logins that own a family here: owners in family.yaml, the repository owner when none are set."""
    p = REPO_ROOT / "families" / family / "family.yaml"
    data = (yaml.safe_load(p.read_text()) or {}) if p.exists() else {}
    return data.get("owners") or [os.environ.get("GITHUB_REPOSITORY_OWNER") or "SuperKali"]


def rejected(pr: dict) -> list[dict]:
    """A bot pull request the maintainer closed without merging: one skip per patch it carried."""
    if pr["state"] != "closed" or pr.get("merged_at") or any(l["name"] == "superseded" for l in pr.get("labels", [])):
        return []
    m = GROUP.search(pr.get("body") or "")
    return [{"action": "skip", "ref": ref, "reason": f"closed without merging in #{pr['number']}", "by": "maintainer",
             "pr": pr["number"]} for ref in (m.group(1).split(",") if m and m.group(1) else [])]


def read(family: str, target: str) -> list[dict]:
    """Commands on the open bot PRs of this target and the recently closed ones. Empty outside GitHub Actions."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        return []
    prs = ours(_api(f"repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=100"), family, target)
    out = []
    recent = [p for p in prs if p["state"] == "open"] + [p for p in prs if p["state"] == "closed"][:20]
    allowed = {o.lower() for o in owners(family)}
    for pr in recent:
        skips = rejected(pr)
        if skips:  # closing counts as a skip only from an owner, the bot or a passer-by do not decide for them
            closer = ((_api(f"repos/{repo}/issues/{pr['number']}").get("closed_by") or {}).get("login") or "").lower()
            out += skips if closer in allowed else []
        for c in _api(f"repos/{repo}/issues/{pr['number']}/comments?per_page=100"):
            if c.get("author_association") not in TRUSTED:
                continue
            for m in COMMAND.finditer(c.get("body") or ""):
                out.append({"action": m.group(1), "ref": m.group(2), "reason": (m.group(3) or "").strip(),
                            "by": c["user"]["login"], "pr": pr["number"]})
    return out


def decisions_path(family: str, target: str) -> Path:
    """One file per target, so the housekeeping pull requests of two targets never edit the same file."""
    return REPO_ROOT / "decisions" / family / f"{target}.yaml"


def load(family: str, target: str) -> dict:
    p = decisions_path(family, target)
    data = (yaml.safe_load(p.read_text()) or {}) if p.exists() else {}
    return {"ignore": data.get("ignore", []) or [], "take": data.get("take", []) or []}


def matches(rule: dict, c) -> bool:
    ref = rule.get("sha") or rule.get("file") or ""
    if rule.get("sha") and c.sha.startswith(rule["sha"]):
        return True
    if rule.get("file") and rule["file"] in (c.patch_file, c.upstream_file, Path(c.overlay).name if c.overlay else ""):
        return True
    return bool(rule.get("subject")) and rule["subject"] == c.subject and not ref


def apply(family: str, target: str, candidates: list, commands: list[dict]) -> bool:
    """Turn commands into rules for the candidates they name. Returns True when decisions/<family>.yaml changed."""
    data = load(family, target)
    changed = False
    for cmd in commands:
        ref = cmd["ref"]
        hit = next((c for c in candidates if (re.fullmatch(r"[0-9a-f]{7,40}", ref) and c.sha.startswith(ref))
                    or ref in (c.patch_file, c.upstream_file, Path(c.overlay).name if c.overlay else "")), None)
        if hit is None:
            log.info(f"/{cmd['action']} {ref}: nothing in this run matches it")
            continue
        rule = {"target": target, "reason": cmd["reason"] or f"/{cmd['action']} by {cmd['by']} in #{cmd['pr']}"}
        rule.update({"file": hit.upstream_file or Path(hit.overlay).name} if (hit.upstream_file or hit.overlay) else {"sha": hit.sha[:12]})
        rule["subject"] = hit.subject
        key = "ignore" if cmd["action"] == "skip" else "take"
        other = "take" if key == "ignore" else "ignore"
        same = lambda r: r.get("sha") == rule.get("sha") and r.get("file") == rule.get("file")  # noqa: E731
        if any(same(r) for r in data[key]):
            continue
        data[other] = [r for r in data[other] if not same(r)]  # the newest command wins
        data[key].append(rule)
        changed = True
        log.info(f"/{cmd['action']} {ref} by {cmd['by']}: recorded")
    if changed:
        p = decisions_path(family, target)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"# Maintainer decisions for {family}/{target}. Written by qlp from /skip and /take comments, edit freely.\n"
                     + yaml.safe_dump({k: v for k, v in data.items() if v}, sort_keys=False, allow_unicode=True))
    return changed
