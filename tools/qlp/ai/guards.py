"""Deterministic checks on an AI resolution. They run without the AI key and have the last word."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MARKER = re.compile(r"^(<{7}|={7}|>{7}|\|{7})( |$)", re.M)
TRIVIAL = {"", "{", "}", "};", "(", ")", ");", "else", "else {", "} else {", "break;", "return;", "return 0;", "return ret;",
           "goto out;", "goto err;", "#endif", "#else", "default:", "*/", "/*"}
STATUS_FIX = {
    "needs_prereq": "Backport the listed prerequisites first, then retry.",
    "needs_context": "Resolve by hand, the excerpts were not enough even with the larger context.",
    "obsolete": "Check that the target already does this, then drop the patch.",
    "cannot_resolve": "Resolve by hand. The model notes say where it got stuck.",
}


@dataclass
class Finding:
    code: str
    severity: str  # error | warning | info
    message: str
    fix: str


@dataclass
class Conflict:
    ours: list[str]
    base: list[str]
    theirs: list[str]


@dataclass
class GuardReport:
    findings: list[Finding] = field(default_factory=list)
    novel_lines: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)  # merged content, only meaningful when passed

    @property
    def passed(self) -> bool:
        return not any(f.severity == "error" for f in self.findings)

    def add(self, code: str, severity: str, message: str, fix: str) -> None:
        self.findings.append(Finding(code, severity, message, fix))


def parse_conflicts(text: str) -> list[str | Conflict]:
    """Split a file with diff3/zdiff3 markers into fixed text and conflict blocks."""
    out: list[str | Conflict] = []
    buf: list[str] = []
    state, cur = "text", None
    for line in text.splitlines(keepends=True):
        tag = line[:7]
        if state == "text" and tag == "<<<<<<<":
            out.append("".join(buf))
            buf, cur, state = [], Conflict([], [], []), "ours"
        elif state == "ours" and tag == "|||||||":
            state = "base"
        elif state in ("ours", "base") and tag == "=======":
            state = "theirs"
        elif state == "theirs" and tag == ">>>>>>>":
            out.append(cur)
            state = "text"
        elif state == "text":
            buf.append(line)
        else:
            getattr(cur, state).append(line)
    if state != "text":
        raise ValueError("unterminated conflict block")
    out.append("".join(buf))
    return out


def _norm(line: str) -> str:
    return " ".join(line.split())


def added_lines(patch: str) -> set[str]:
    return {_norm(l[1:]) for l in patch.splitlines() if l.startswith("+") and not l.startswith("+++")}


def _bad_path(path: str) -> bool:
    parts = path.split("/")
    return path.startswith("/") or ".." in parts or parts[0] in (".git", ".github")


def check_resolution(conflicted: dict[str, str], result: dict, allowed_write: list[str], upstream_patch: str,
                     max_novel: int = 3, ratio_range: tuple[float, float] = (0.7, 1.3), min_jaccard: float = 0.6) -> GuardReport:
    rep = GuardReport()
    status = result.get("status")
    if status != "resolved":
        rep.add(status or "no-status", "error", f"The model answered {status!r}.", STATUS_FIX.get(status, "Resolve by hand."))
        return rep

    answers: dict[tuple[str, int], str] = {}
    for r in result.get("resolutions", []):
        key = (r["path"], r["hunk"])
        if _bad_path(r["path"]):
            rep.add("bad-path", "error", f"The reply writes to a forbidden path: {r['path']}.", "Discard the reply. This is never legitimate.")
        elif r["path"] not in conflicted:
            rep.add("extra-file", "error", f"The reply touches {r['path']}, which was not in conflict.", "Discard the reply and resolve by hand.")
        elif r["path"] not in allowed_write:
            rep.add("not-allowed", "error", f"{r['path']} is not in the allowed files.", "Discard the reply. Check allowed_write for this task.")
        elif key in answers:
            rep.add("duplicate-hunk", "error", f"Hunk {r['hunk']} of {r['path']} is answered twice.", "Retry once, then resolve by hand.")
        answers[key] = r["text"]

    up_added = added_lines(upstream_patch)
    ai_added: set[str] = set()
    up_side: set[str] = set()
    for path, original in conflicted.items():
        parts = parse_conflicts(original)
        merged, hunk = [], 0
        for i, part in enumerate(parts):
            if isinstance(part, str):
                merged.append(part)
                continue
            hunk += 1
            text = answers.pop((path, hunk), None)
            if text is None:
                rep.add("missing-hunk", "error", f"Hunk {hunk} of {path} has no resolution.", "Retry once, then resolve that hunk by hand.")
                continue
            if MARKER.search(text):
                rep.add("markers-left", "error", f"Hunk {hunk} of {path} still contains conflict markers.", "Retry once, then resolve by hand.")
            if text and not text.endswith("\n"):
                text += "\n"
            res = text.splitlines()
            before = [l for l in parts[i - 1].splitlines() if _norm(l) not in TRIVIAL][-1:]
            after = [l for l in parts[i + 1].splitlines() if _norm(l) not in TRIVIAL][:1]
            if res and ((before and _norm(res[0]) == _norm(before[0])) or (after and _norm(res[-1]) == _norm(after[0]))):
                rep.add("dup-context", "warning", f"Hunk {hunk} of {path} seems to repeat a context line.",
                        "Check the lines around the hunk for duplicates before accepting.")
            known = {_norm(l) for l in part.ours + part.base + part.theirs} | up_added
            for line in res:
                if _norm(line) not in known and _norm(line) not in TRIVIAL:
                    rep.novel_lines.append(f"{path}#{hunk}: {line.rstrip()}")
            ours = {_norm(l) for l in part.ours}
            ai_added |= {_norm(l) for l in res} - ours - TRIVIAL
            up_side |= {_norm(l) for l in part.theirs} - {_norm(l) for l in part.base} - TRIVIAL
            merged.append(text)
        rep.files[path] = "".join(merged)
    for path, hunk in answers:
        if path in conflicted:
            rep.add("unknown-hunk", "error", f"The reply answers hunk {hunk} of {path}, which does not exist.", "Discard the reply.")

    if rep.novel_lines:
        sev = "error" if len(rep.novel_lines) > max_novel else "warning"
        rep.add("novel-lines", sev, f"{len(rep.novel_lines)} written lines come from neither side nor the upstream patch.",
                "Read each listed line. Accept only API adaptations you can explain.")
    if len(up_side) >= 3:
        ratio = len(ai_added) / len(up_side)
        jaccard = len(ai_added & up_side) / (len(ai_added | up_side) or 1)
        rep.metrics.update(ratio=round(ratio, 2), jaccard=round(jaccard, 2))
        if not ratio_range[0] <= ratio <= ratio_range[1]:
            rep.add("size-mismatch", "error", f"The resolution adds {ratio:.0%} of the lines the incoming side adds.",
                    "Compare with the upstream commit by hand. A large gap usually means a missing prerequisite.")
        elif jaccard < min_jaccard:
            rep.add("low-similarity", "warning", f"Only {jaccard:.0%} of the written lines match the incoming change.",
                    "Check that the upstream intent is applied and not rewritten.")
    rep.metrics["novel_lines"] = len(rep.novel_lines)
    return rep
