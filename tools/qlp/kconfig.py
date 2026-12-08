"""Commits that only touch arch/*/configs become kernel.config changes, never patches.

Armbian builds from its own kernel config, so a defconfig hunk changes nothing on the board. The options such a
commit enables are compared with our config expanded by olddefconfig: when ours already has them the commit is
carried, otherwise the missing ones are set in kernel.config and kept only if olddefconfig keeps them too.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from . import build, evidence

DEFCONFIG = re.compile(r"^arch/[^/]+/configs/")
ENABLE = re.compile(r"^\+(CONFIG_[A-Za-z0-9_]+)=([ym])\s*$", re.M)
LINE = r"^(?:CONFIG_{0}=.*|# CONFIG_{0} is not set)$"


def only_defconfig(paths: list[str]) -> bool:
    return bool(paths) and all(DEFCONFIG.match(p) for p in paths)


def wanted(diff: str) -> dict[str, str]:
    """Options the commit turns on, CONFIG_ prefix dropped. Disabled or removed options are not followed."""
    return {m.group(1).removeprefix("CONFIG_"): m.group(2) for m in ENABLE.finditer(diff)}


def missing(want: dict[str, str], config: dict[str, str]) -> dict[str, str]:
    """Options our expanded config does not have on. y against m counts as on: the board gets the driver either way."""
    return {k: v for k, v in want.items() if config.get(k, config.get(f"CONFIG_{k}")) not in ("y", "m")}


def edit(text: str, options: dict[str, str]) -> str:
    """Set the options in place, or add them at the end."""
    for sym, val in options.items():
        line = f"CONFIG_{sym}={val}"
        pat = re.compile(LINE.format(re.escape(sym)), re.M)
        text = pat.sub(line, text, count=1) if pat.search(text) else text.rstrip("\n") + f"\n{line}\n"
    return text


def _olddefconfig(work: Path, text: str) -> dict[str, str]:
    (work / ".config").write_text(text)
    r = subprocess.run(build.make_cmd("-s", "ARCH=arm64", "olddefconfig"), cwd=work, env=build.clean_env(),
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"olddefconfig failed: {r.stderr.strip()[-300:]}")
    return evidence.load_config(work / ".config")


def _savedefconfig(work: Path, text: str) -> str:
    _olddefconfig(work, text)
    r = subprocess.run(build.make_cmd("-s", "ARCH=arm64", "savedefconfig"), cwd=work, env=build.clean_env(),
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"savedefconfig failed: {r.stderr.strip()[-300:]}")
    return (work / "defconfig").read_text()


def _body(text: str) -> list[str]:
    return [l for l in text.splitlines() if l and not l.startswith("# Armbian")]


def normalize(original: str, edited: str, work: Path) -> str:
    """Put the new options where savedefconfig puts them, like the Armbian config tooling does, when the file is a
    savedefconfig of our tree. Otherwise the edited text with the options at the end is kept."""
    try:
        if _body(_savedefconfig(work, original)) != _body(original):
            return edited
        header = [l for l in original.splitlines() if l.startswith("# Armbian")]
        return "\n".join(header + _body(_savedefconfig(work, edited))) + "\n"
    except RuntimeError:
        return edited


def apply(path: Path, options: dict[str, str], work: Path) -> tuple[str, dict[str, str]]:
    """New kernel.config text and the options olddefconfig dropped (unknown symbol or unmet dependency)."""
    original = path.read_text()
    text = edit(original, options)
    after = _olddefconfig(work, text)
    dropped = {k: v for k, v in options.items() if after.get(k, after.get(f"CONFIG_{k}")) not in ("y", "m")}
    if dropped:
        text = edit(original, {k: v for k, v in options.items() if k not in dropped})
    return normalize(original, text, work), dropped
