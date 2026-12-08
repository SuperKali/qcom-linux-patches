"""Apply a target's series with Armbian's own patch semantics (GNU patch -N, fuzz allowed)."""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .layout import target_dir

sys.path.insert(0, str(Path(__file__).parent / "vendor_armbian"))
from common import patching_utils  # noqa: E402

logging.getLogger("common").setLevel(logging.ERROR)
logging.getLogger("patching_utils").setLevel(logging.ERROR)
logging.getLogger().setLevel(logging.ERROR)


@dataclass
class ApplyResult:
    total: int = 0
    applied: int = 0
    problems: dict[str, list[str]] = field(default_factory=dict)  # patch -> problem tags

    @property
    def failed(self) -> list[str]:
        return [p for p, t in self.problems.items() if {"failed_apply", "missing_file"} & set(t)]

    def summary(self) -> str:
        return f"{self.total} total patches; {self.applied} applied; {len(self.problems)} with problems"


def ordered_patch_files(archive: Path) -> list[patching_utils.PatchFileInDir]:
    """Same ordering as lib/tools/patching.py: series.conf first, then files sorted by name, empty files skipped."""
    root = patching_utils.PatchRootDir(str(archive), "core", "kernel", str(archive))
    pdir = patching_utils.PatchDir(root, patching_utils.PatchSubDir("", "common"), str(archive))
    series = pdir.find_series_patch_files()
    pdir.find_files_patch_files()
    by_name = {f.file_name: f for f in pdir.patch_files}
    normal = [f for _, f in sorted(by_name.items()) if os.path.getsize(f.full_file_path()) > 0]
    return series + normal


def apply_series(family: str, target: str, work: Path, archive: Path | None = None, after_each=None) -> ApplyResult:
    """after_each(name, patch): called after every patch, the tracker commits each one so blame names the patch."""
    archive = archive or target_dir(family, target) / "archive"
    res = ApplyResult()
    options = {"allow_recreate_existing_files": False, "set_patch_date": False}
    for pf in ordered_patch_files(archive):
        for patch in pf.split_patches_from_file():
            res.total += 1
            name = patch.parent.file_name + (f":{patch.counter}" if pf.multiple_patches_in_file else "")
            try:
                patch.parse_patch()
                patch.apply_patch(str(work), options)
                res.applied += 1
            except Exception:  # apply_patch raises on failed_apply, problems already tagged
                if not patch.problems:
                    patch.problems.append("invalid_diff")
            if patch.problems:
                res.problems[name] = sorted(set(patch.problems))
            if after_each:
                after_each(name, patch)
    return res
