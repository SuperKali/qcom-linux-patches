"""Deterministic relevance filter. Only the commits it cannot decide go to the AI triage (T6)."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass

COMPATIBLE = re.compile(r"compatible\s*=\s*([^;]+);")
QUOTED = re.compile(r'"([a-z0-9][a-z0-9_.+-]*,[a-z0-9_.+-]+)"')
OTHER_ARCH = ("arch/x86/", "arch/riscv/", "arch/powerpc/", "arch/mips/", "arch/loongarch/", "arch/s390/", "arch/sparc/",
              "arch/arm/", "arch/m68k/", "arch/parisc/", "arch/sh/", "arch/um/", "arch/xtensa/", "arch/alpha/", "arch/arc/",
              "arch/csky/", "arch/hexagon/", "arch/microblaze/", "arch/nios2/", "arch/openrisc/")
NOISE = ("tools/testing/", "Documentation/translations/", "samples/", "LICENSES/")


@dataclass
class Verdict:
    decision: str  # take | skip | undecided
    reason: str


def dts_compatibles(text: str) -> set[str]:
    """Every "vendor,device" string used in compatible properties of a dts/dtsi/dtso."""
    out: set[str] = set()
    for m in COMPATIBLE.finditer(text):
        out |= set(QUOTED.findall(m.group(1)))
    return out


def classify(paths: list[str], diff: str, our_paths: list[str], compatibles: set[str]) -> Verdict:
    """our_paths are the fnmatch patterns of the family source; compatibles come from our board device trees."""
    if not paths:
        return Verdict("skip", "empty commit")
    hits = [p for p in paths if any(fnmatch.fnmatch(p, pat) or p.startswith(pat.rstrip("*")) for pat in our_paths)]
    if hits:
        return Verdict("take", f"touches {hits[0]}")
    used = sorted(c for c in set(QUOTED.findall(diff)) if c in compatibles)
    if used:
        return Verdict("take", f"matches compatible {used[0]}")
    if all(p.startswith(OTHER_ARCH + NOISE) for p in paths):
        return Verdict("skip", "other architectures or test-only files")
    dts = [p for p in paths if p.startswith("arch/arm64/boot/dts/")]
    if dts and len(dts) == len(paths) and not any(p.startswith("arch/arm64/boot/dts/qcom/") for p in dts):
        return Verdict("skip", "device trees of other vendors")
    return Verdict("undecided", "needs triage")
