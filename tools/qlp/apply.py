"""Apply a target's series with Armbian's own patch semantics (GNU patch -N, fuzz allowed)."""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .layout import target_dir

sys.path.insert(0, str(Path(__file__).parent / "vendor_armbian"))
from common import dt_makefile_patcher, patching_config, patching_utils  # noqa: E402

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


def bare_files(work: Path, archive: Path) -> list[str]:
    """Copy dt/ and overlay/ files and patch the DT Makefiles, as Armbian does after the patches. Returns the files copied."""
    cfg_file = archive / "0000.patching_config.yaml"
    if not cfg_file.exists():
        return []
    pconfig = patching_config.PatchingConfig([str(cfg_file)])
    roots = {"core": [patching_utils.PatchRootDir(str(archive), "core", "kernel", str(archive))]}
    params = dt_makefile_patcher.AutoPatcherParams(pconfig, str(work), ["core"], roots, False, None)
    copied: list[str] = []
    if pconfig.has_dts_directories:
        copied += [f for d in dt_makefile_patcher.copy_bare_files(params, "dt") for f in d.files]
    if pconfig.has_overlay_directories:
        copied += [f for d in dt_makefile_patcher.copy_bare_files(params, "overlay") for f in d.files]
    if pconfig.has_autopatch_makefile_dt_configs:
        for c in pconfig.autopatch_makefile_dt_configs:
            params.dir_dt_files_copied.setdefault(c.directory, [])
        dt_makefile_patcher.auto_patch_all_dt_makefiles(params)
    return [str(Path(f).relative_to(work)) for f in copied]
