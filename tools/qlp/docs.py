"""Generated README sections, rebuilt by `qlp docs` from family.yaml and armbian.lock.yaml."""

from __future__ import annotations

import re
from pathlib import Path

from .importer import load_lock
from .layout import REPO_ROOT, all_families, load_family, target_dir

README = REPO_ROOT / "README.md"
START, END = "<!-- boards:start -->", "<!-- boards:end -->"


def _base(info: dict) -> str:
    kind, _, name = info["KERNELBRANCH"].partition(":")
    src = info.get("KERNELSOURCE", "")
    repo = re.sub(r"^https://github.com/|\.git$", "", src) if src else "mainline"
    return f"`{name}` ({repo})" if src else f"`{name}`"


def _count(family: str, target: str) -> tuple[int, int]:
    archive = target_dir(family, target) / "archive"
    patches = len([p for p in archive.glob("*.patch") if p.stat().st_size > 0])
    overlays = len(list((archive / "overlay").glob("*.dtso"))) if (archive / "overlay").is_dir() else 0
    return patches, overlays


def boards_table() -> str:
    rows = ["| SoC | Boards | Branch | Base | Patches | Overlays |", "|:--|:--|:--|:--|--:|--:|"]
    for fam in all_families():
        f, lock = load_family(fam), load_lock(fam)
        boards = "<br>".join(b["title"] for b in f["boards"])
        for i, (target, info) in enumerate(lock["targets"].items()):
            patches, overlays = _count(fam, target)
            soc = f"**{fam}**" if i == 0 else ""
            rows.append(f"| {soc} | {boards if i == 0 else ''} | {target} | {_base(info)} | {patches} | {overlays or '-'} |")
        if lock.get("uboot"):
            ub = lock["uboot"]
            n = len(list((REPO_ROOT / "families" / fam / "u-boot" / "archive").glob("*.patch")))
            repo = re.sub(r"^https://github.com/|\.git$", "", ub["BOOTSOURCE"])
            rows.append(f"|  |  | u-boot | `{ub['BOOTBRANCH'].partition(':')[2]}` ({repo}) | {n} | - |")
    sha = load_lock(all_families()[0])["armbian_sha"][:12]
    return "\n".join(rows) + f"\n\n<sub>Imported from armbian/build `{sha}`. Run `./qlp docs` to refresh this table.</sub>"


def update_readme() -> bool:
    text = README.read_text()
    new = re.sub(re.escape(START) + r".*?" + re.escape(END), f"{START}\n{boards_table()}\n{END}", text, flags=re.S)
    if new != text:
        README.write_text(new)
    return new != text
