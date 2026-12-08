"""Versions that move under the tracker: stable releases, a new mainline major, vendor branches of a newer
major, the kernel ROCKNIX builds. The tracker follows fixed patterns (linux-7.3.N), so without this check it
would keep tracking an old series and stay quiet.

Returns (problems, notes): problems keep the status issue open, notes are only shown in it.
"""

from __future__ import annotations

import re
import subprocess

STABLE = "https://github.com/gregkh/linux"
VERSION = re.compile(r"(\d+)")


def _key(name: str) -> tuple[int, ...]:
    return tuple(int(x) for x in VERSION.findall(name))


def _tags(repo: str, glob: str) -> list[str]:
    out = subprocess.run(["git", "ls-remote", "--tags", "--refs", repo, glob], capture_output=True, text=True, timeout=120).stdout
    return [l.split("refs/tags/", 1)[1] for l in out.splitlines() if "refs/tags/" in l]


def _heads(repo: str) -> list[str]:
    out = subprocess.run(["git", "ls-remote", "--heads", repo], capture_output=True, text=True, timeout=120).stdout
    return [l.split("refs/heads/", 1)[1] for l in out.splitlines() if "refs/heads/" in l]


def any_version(pattern: str) -> str:
    """The same branch pattern with the version numbers opened up: ^linux-7\\.3\\.\\d+$ -> ^linux-\\d+\\.\\d+\\.\\d+$."""
    return re.sub(r"(?<![\\\d])\d+(?=\\\.)", r"\\d+", pattern)


def base_version(kernelbranch: str) -> tuple[int, ...]:
    """tag:v7.3.1 -> (7, 3, 1), branch:linux-7.3.y -> (7, 3)."""
    return _key(kernelbranch.partition(":")[2].replace(".y", ""))


def stable(kernelbranch: str, tags: list[str] | None = None) -> tuple[list[str], list[str]]:
    problems, notes = [], []
    ours = base_version(kernelbranch)
    if len(ours) < 2:
        return problems, notes
    tags = tags if tags is not None else _tags(STABLE, "v*")
    releases = [t for t in tags if re.fullmatch(r"v\d+\.\d+(\.\d+)?", t)]
    series = sorted((t for t in releases if _key(t)[:2] == ours[:2]), key=_key)
    if series and len(ours) == 3 and _key(series[-1]) > ours:
        newest = _key(series[-1])
        behind = newest[2] - ours[2] if len(newest) == 3 else 1
        notes.append(f"stable {series[-1]} is out, the base is v{'.'.join(map(str, ours))} "
                     f"({behind} {'release' if behind == 1 else 'releases'} behind)")
    majors = sorted({_key(t)[:2] for t in releases if len(_key(t)) >= 2})
    newer = [m for m in majors if m > ours[:2]]
    if newer:
        problems.append(f"Linux {'.'.join(map(str, newer[-1]))} is released, this target is still on "
                        f"{'.'.join(map(str, ours[:2]))}: move it in armbian/build, then update family.yaml")
    return problems, notes


def vendor(source: dict, tracked: str, heads: list[str] | None = None) -> list[str]:
    """A vendor branch of a newer major than the one family.yaml follows."""
    heads = heads if heads is not None else _heads(source["repo"])
    wide = any_version(source["branch_pattern"])
    found = sorted((h for h in heads if re.match(wide, h)), key=_key)
    if found and _key(found[-1])[:2] > _key(tracked)[:2]:
        return [f"{source['id']} has {found[-1]}, newer than the {tracked} series family.yaml follows "
                f"(branch_pattern {source['branch_pattern']})"]
    return []


def rocknix(release: str, kernelbranch: str) -> list[str]:
    ours = base_version(kernelbranch)[:2]
    theirs = _key(release)[:2]
    if theirs and ours and theirs != ours:
        return [f"ROCKNIX builds this device on {'.'.join(map(str, theirs))} and we are on {'.'.join(map(str, ours))}: "
                f"their patches are applied on their release, then cherry-picked onto ours"]
    return []
