"""Split the picks of a run into pull requests: one per upstream series or topic.

A group holds the commits of one mailing list series, one mainline fix, one file of a patch-dir source, or the
file syncs of a run. Vendor commits often lack a Link: tag, but the patches of one series keep the date they were
posted, so consecutive commits whose author dates are within two minutes form a series too, whoever wrote them.
Commits the AI says depend on each other share a group. Each group must apply on our series alone, so it can be
merged or closed without the others: a group that does not is merged with the earlier groups it builds on.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import log

LINK = re.compile(r"^Link: https?://(?:lore\.kernel\.org/(?:r/|[\w.-]+/)?|patch\.msgid\.link/)([^\s/>]+)", re.M)
SERIES_TAIL = re.compile(r"-\d+-[^@]*@.*$|-\d+@.*$|@.*$")
SLUG = re.compile(r"[^a-z0-9]+")
SAME_SERIES_S = 120


@dataclass
class Group:
    id: str
    key: str
    shas: list[str]
    title: str = ""
    text: str = ""          # why and what, from the AI or from the assessment
    test: str = ""
    risk: str = ""
    described_by: str = ""  # ai or rules
    paths: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def series_id(message: str) -> str:
    """The series a patch was posted in, from its Link: tag. b4 and git send-email ids drop the patch number."""
    m = LINK.search(message)
    return SERIES_TAIL.sub("", m.group(1)) if m else ""


def prefix(subject: str) -> str:
    """Subject prefix in kernel style, "drm/msm/dp" from "drm/msm/dp: fix HPD", lower case."""
    head = subject.rsplit(": ", 1)[0] if ": " in subject else ""
    return " ".join(head.lower().split())


def slug(text: str, n: int = 40) -> str:
    return SLUG.sub("-", text.lower()).strip("-")[:n].rstrip("-") or "patch"


def special(c) -> str:
    """Key of a pick that never joins a series: file syncs, mainline fixes and patch-dir files."""
    if c.follows or c.overlay:
        return "sync"
    if getattr(c, "config_file", ""):  # every config pick edits the same file
        return "config"
    if c.fixes:
        return f"fix:{c.sha[:12]}"
    if c.upstream_file:
        return f"file:{c.upstream_file}"
    return ""


def group_id(key: str, first) -> str:
    """Stable across runs while the group keeps its key, so the same pull request is updated."""
    kind = key.partition(":")[0]
    if kind in ("sync", "config"):
        return {"sync": "sync-files", "config": "kernel-config"}[kind]
    words = first.upstream_file if kind == "file" else first.subject
    return f"{'series' if kind == 'run' else kind}-{slug(words)}-{hashlib.sha1(key.encode()).hexdigest()[:6]}"


def _info(work: Path, sha: str) -> tuple[int, str]:
    """Author date and message of a commit."""
    out = subprocess.run(["git", "log", "-1", "--format=%at%n%B", sha], cwd=work, capture_output=True, text=True).stdout
    ts, _, msg = out.partition("\n")
    return int(ts or 0), msg


def keys_of(picked: list, work: Path) -> dict[str, str]:
    keys: dict[str, str] = {}
    prev: tuple[int, str] | None = None
    for c in picked:
        k = special(c)
        if k:
            keys[c.sha], prev = k, None
            continue
        ts, msg = _info(work, c.sha)
        sid = series_id(msg)
        if sid:
            k = f"series:{sid}"
        elif prev and ts and abs(ts - prev[0]) <= SAME_SERIES_S:
            k = prev[1]
        else:
            k = f"run:{ts}:{c.sha[:12] if not ts else ''}"
        keys[c.sha], prev = k, (ts, k)
    return keys


def plan(picked: list, work: Path) -> list[Group]:
    """Groups in the order their first commit comes upstream."""
    parent: dict[str, str] = {}

    def find(k: str) -> str:
        while parent.setdefault(k, k) != k:
            k = parent[k]
        return k

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb, key=order.get)] = min(ra, rb, key=order.get)

    keys = keys_of(picked, work)
    order: dict[str, int] = {}
    for c in picked:
        order.setdefault(keys[c.sha], len(order))
        find(keys[c.sha])
    for c in picked:  # the AI said this commit needs another one we take
        for d in (c.ai or {}).get("depends_on", []):
            dep = next((x for x in picked if len(d) >= 7 and x.sha.startswith(d)), None)
            if dep:
                union(keys[c.sha], keys[dep.sha])
    out: dict[str, Group] = {}
    for c in picked:
        root = find(keys[c.sha])
        g = out.get(root)
        if g is None:
            g = out[root] = Group(id=group_id(root, c), key=root, shas=[])
        g.shas.append(c.sha)
        g.paths += [p for p in c.paths if p not in g.paths]
    return list(out.values())


def _pick(work: Path, series: str, locals_: list[str], env: dict) -> bool:
    subprocess.run(["git", "reset", "-q", "--hard", series], cwd=work, check=True)
    for sha in locals_:
        r = subprocess.run(["git", "cherry-pick", "--allow-empty", sha], cwd=work, capture_output=True, text=True, env=env)
        if r.returncode != 0:
            subprocess.run(["git", "cherry-pick", "--abort"], cwd=work, capture_output=True)
            return False
    return True


def standalone(groups: list[Group], local: dict[str, str], work: Path, series: str, identity: dict) -> tuple[list[Group], dict[str, str]]:
    """Make every group apply on the series alone. Returns the groups and the local commit of each pick in its group.

    local maps a pick to its commit on top of the whole stack. A group that fails alone takes in the earlier
    groups that touch the same files (or all earlier ones when none does) until it applies.
    """
    env = {**os.environ, **identity}
    groups = list(groups)
    alone: dict[str, str] = {}
    i = 0
    while i < len(groups):
        g = groups[i]
        commits = [local[s] for s in g.shas if s in local]
        if not commits or _pick(work, series, commits, env):
            if commits:
                tip = subprocess.run(["git", "rev-list", "--reverse", f"{series}..HEAD"], cwd=work, capture_output=True,
                                     text=True, check=True).stdout.split()
                alone.update(zip([s for s in g.shas if s in local], tip))
            i += 1
            continue
        earlier = [h for h in groups[:i] if set(h.paths) & set(g.paths)] or groups[:i]
        if not earlier:  # cannot happen when the stack applied, keep it rather than loop
            log.warn(f"{g.id} does not apply alone and has nothing to merge with")
            i += 1
            continue
        log.info(f"{g.id} needs {', '.join(h.id for h in earlier)}, merged into one pull request")
        first = earlier[0]
        merged = [s for h in groups[: i + 1] if h is g or h in earlier for s in h.shas]
        first.shas = [s for s in local if s in merged] + [s for s in merged if s not in local]
        first.paths = list(dict.fromkeys(p for h in [*earlier, g] for p in h.paths))
        groups = [h for h in groups if h is first or (h not in earlier and h is not g)]
        i = groups.index(first)
        for s in first.shas:
            alone.pop(s, None)
    return groups, alone
