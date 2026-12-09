"""What a kernel release took away that our patches still use: a firmware name, a compatible, a property or a
function the release removed while one of our patches keeps referring to it. A rebase applies cleanly in that case
and the build may pass, so only this check sees it."""

from __future__ import annotations

import re
from pathlib import Path

from .gitops import git

STRING = re.compile(r'"([^"\\\n]{6,})"')
IDENT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{5,}\b")
SKIP = re.compile(r"^(?:[-+]{3} |diff |index |@@)")


def _tokens(line: str) -> set[str]:
    strings = set(STRING.findall(line))
    code = STRING.sub("", line.split("/*")[0].split("//")[0])
    return strings | {t for t in IDENT.findall(code) if "_" in t or any(ch.isdigit() for ch in t)}


def _diff_tokens(diff: str) -> tuple[dict[str, str], set[str]]:
    """Tokens on removed lines with their file, and every token on an added line."""
    removed: dict[str, str] = {}
    added: set[str] = set()
    path = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else path
        elif line.startswith("--- a/"):
            path = line[6:]
        elif SKIP.match(line):
            continue
        elif line.startswith("-"):
            for t in _tokens(line[1:]):
                removed.setdefault(t, path)
        elif line.startswith("+"):
            added |= _tokens(line[1:])
    return removed, added


def _added_by(work: Path, sha: str) -> dict[str, set[str]]:
    """Token -> files where this commit adds a line with it."""
    out: dict[str, set[str]] = {}
    path = ""
    for line in git("show", "--format=", "-U0", sha, cwd=work, check=False).splitlines():
        if line.startswith("+++ b/"):
            path = line[6:]
        elif line.startswith("+") and not SKIP.match(line):
            for t in _tokens(line[1:]):
                out.setdefault(t, set()).add(path)
    return out


def _files_with(work: Path, rev: str, token: str) -> set[str]:
    hits = git("grep", "-l", "-F", "-e", token, rev, "--", cwd=work, check=False)
    return {h.split(":", 1)[1] for h in hits.splitlines() if ":" in h}


def removed_uses(work: Path, span: list[str], series: dict[str, str], tip: str) -> list[dict]:
    """[{patch, token, was}] for each token the release removed (gone from the new base) that a patch of ours adds,
    when nothing else in the rebuilt tree still has it. was is the file the release removed it from."""
    removed, added = _diff_tokens(git("diff", "-U0", span[0], span[1], cwd=work, check=False))
    gone = {t: f for t, f in removed.items() if t not in added}
    found: list[dict] = []
    if not gone:
        return found
    ours = {patch: {t: w for t, w in _added_by(work, sha).items() if t in gone} for patch, sha in series.items()}
    where: dict[str, set[str]] = {}
    for tokens in ours.values():
        for t, files in tokens.items():
            where.setdefault(t, set()).update(files)
    still = {t for t in where if _files_with(work, span[1], t) or _files_with(work, tip, t) - where[t]}
    for patch, tokens in ours.items():  # still: the new base or a file none of our patches adds it to has it
        found += [{"patch": patch, "token": t, "was": gone[t]} for t in sorted(tokens) if t not in still]
    return found
