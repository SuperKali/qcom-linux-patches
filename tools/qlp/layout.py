"""Mapping between armbian/build paths and this repository's layout."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
FAMILIES_DIR = REPO_ROOT / "families"


@dataclass(frozen=True)
class Mirror:
    """One armbian/build directory or file mirrored into the repo."""
    armbian: str          # path in armbian/build
    repo: Path            # path in this repo
    is_dir: bool


def load_family(name: str) -> dict:
    with open(FAMILIES_DIR / name / "family.yaml") as f:
        return yaml.safe_load(f)


def all_families() -> list[str]:
    return sorted(p.parent.name for p in FAMILIES_DIR.glob("*/family.yaml"))


def target_dir(family: str, target: str) -> Path:
    return FAMILIES_DIR / family / "targets" / target


def mirrors_for(family: str, lock: dict) -> list[Mirror]:
    """Every armbian path owned by this family, from the resolved armbian.lock.yaml."""
    out: list[Mirror] = []
    for target, info in lock["targets"].items():
        tdir = target_dir(family, target)
        out.append(Mirror(f"patch/kernel/{info['KERNELPATCHDIR']}", tdir / "archive", True))
        out.append(Mirror(f"config/kernel/{info['LINUXCONFIG']}.config", tdir / "kernel.config", False))
    uboot = lock.get("uboot")
    if uboot:
        out.append(Mirror(f"patch/u-boot/{uboot['BOOTPATCHDIR']}", FAMILIES_DIR / family / "u-boot" / "archive", True))
    return out
