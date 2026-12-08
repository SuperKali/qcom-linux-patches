"""What a base bump would do: apply the series on the newest release of the same stable series.

Armbian owns KERNELBRANCH, so the bot does not move it. It tells what moving it would take: patches that
are already in the new release (to drop), patches that no longer apply (to rebase), and how many need fuzz.
The same check explains a series that stops applying on a floating branch such as linux-7.3.y.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import log, watch
from .apply import apply_series
from .gitops import fetch_base, worktree
from .layout import target_dir


@dataclass
class BumpCheck:
    to: str
    applied: int = 0
    total: int = 0
    drop: list[str] = field(default_factory=list)     # already in the new base
    rebase: list[str] = field(default_factory=list)   # does not apply any more
    fuzz: int = 0

    def summary(self) -> str:
        parts = [f"on {self.to} {self.applied - self.fuzz} of {self.total} patches apply cleanly"]
        if self.fuzz:
            parts.append(f"{self.fuzz} with fuzz")
        if self.drop:
            parts.append(f"{len(self.drop)} already in {self.to} and can be dropped: {', '.join(self.drop)}")
        if self.rebase:
            parts.append(f"{len(self.rebase)} need a rebase: {', '.join(self.rebase)}")
        return ", ".join(parts)


def classify(work: Path, archive: Path, failed: list[str]) -> tuple[list[str], list[str]]:
    """Split failed patches into already applied (a reverse dry run succeeds) and needing a rebase."""
    drop, rebase = [], []
    for name in failed:
        file = name.split(":")[0]
        r = subprocess.run(["patch", "-p1", "-R", "--dry-run", "--batch", "-f", "-i", str(archive / file)],
                           cwd=work, capture_output=True, text=True)
        (drop if r.returncode == 0 and ":" not in name else rebase).append(file)
    return drop, rebase


def check(family: str, target: str, kernelbranch: str, tags: list[str] | None = None) -> BumpCheck | None:
    """None when the base is not a stable tag or is already the newest one."""
    ours = watch.base_version(kernelbranch)
    if not kernelbranch.startswith("tag:") or len(ours) != 3:
        return None
    tags = tags if tags is not None else watch._tags(watch.STABLE, f"v{ours[0]}.{ours[1]}.*")
    newer = sorted((t for t in tags if watch._key(t)[:2] == ours[:2] and len(watch._key(t)) == 3 and watch._key(t) > ours),
                   key=watch._key)
    if not newer:
        return None
    to = newer[-1]
    archive = target_dir(family, target) / "archive"
    sha = fetch_base(None, f"tag:{to}")
    wt = worktree(f"bump-{family}-{target}", sha)
    res = apply_series(family, target, wt, archive)
    out = BumpCheck(to=to, applied=res.applied, total=res.total,
                    fuzz=sum(1 for t in res.problems.values() if "needs_rebase" in t))
    out.drop, out.rebase = classify(wt, archive, res.failed)
    log.info(f"bump check: {out.summary()}")
    return out
