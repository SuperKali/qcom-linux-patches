"""Compile what a set of backports touches, with our full kernel config. Proof that they build on our base."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from rich.markup import escape

from . import evidence, log
from .gitops import CACHE

CROSS = "aarch64-linux-gnu-"
ERROR = re.compile(r"(error:|Error \d|undefined reference|No rule to make target)", re.I)


def available() -> bool:
    return shutil.which(f"{CROSS}gcc") is not None


def _env(work: Path) -> dict:
    env = {**os.environ, "ARCH": "arm64", "CROSS_COMPILE": CROSS, "KBUILD_BUILD_TIMESTAMP": "qlp",
           "KBUILD_BUILD_USER": "qlp", "KBUILD_BUILD_HOST": "qlp"}
    if shutil.which("ccache"):
        env.update({"CCACHE_DIR": str(CACHE / "ccache"), "CCACHE_BASEDIR": str(work), "CCACHE_NOHASHDIR": "1",
                    "CCACHE_COMPILERCHECK": "content", "CCACHE_MAXSIZE": "1500M"})
    return env


def _make(work: Path, *targets: str, timeout: int = 1800) -> tuple[bool, str, float]:
    start = time.monotonic()
    cc = [f"CC=ccache {CROSS}gcc"] if shutil.which("ccache") else []
    r = subprocess.run(["make", f"-j{os.cpu_count() or 2}", *cc, *targets], cwd=work, env=_env(work), capture_output=True,
                       text=True, timeout=timeout)
    return r.returncode == 0, r.stdout + r.stderr, time.monotonic() - start


def excerpt(output: str, limit: int = 30) -> str:
    lines = output.splitlines()
    picked: list[str] = []
    for i, line in enumerate(lines):
        if ERROR.search(line):
            picked += lines[max(0, i - 2):i + 3]
        if len(picked) >= limit:
            break
    return "\n".join(dict.fromkeys(picked).keys()) if picked else "\n".join(lines[-limit:])


def _makefile_dir(work: Path, rel: str) -> str | None:
    d = Path(rel).parent
    while str(d) not in ("", "."):
        if (work / d / "Makefile").exists() or (work / d / "Kbuild").exists():
            return f"{d}/"
        d = d.parent
    return None


def targets_for(paths: list[str], work: Path, config: dict[str, str], chain: set[str], dtbs: list[str]) -> list[str]:
    """Objects for touched .c/.S files we build, the directory for touched local headers, board dtbs for DT changes."""
    out: list[str] = []
    for p in paths:
        if p.endswith((".c", ".S")) and (work / p).exists():
            built, _ = evidence.is_built(work, p, config)
            if built:
                out.append(str(Path(p).with_suffix(".o")))
        elif p.endswith(".h") and p.startswith(("drivers/", "sound/")):
            d = _makefile_dir(work, p)
            if d:
                out.append(d)
        elif p in chain:
            out += dtbs
    return list(dict.fromkeys(out))


def build(work: Path, targets: list[str]) -> dict[str, str]:
    """Return target -> error excerpt for every target that failed. Empty means everything built."""
    failed: dict[str, str] = {}
    ok, out, took = _make(work, "olddefconfig")
    if not ok:
        return {"olddefconfig": excerpt(out)}
    ok, out, took = _make(work, "prepare")
    log.info(f"make prepare: {'ok' if ok else 'failed'} in {took:.0f} s")
    if not ok:
        return {"prepare": excerpt(out)}
    for t in targets:
        ok, out, took = _make(work, t)
        if ok:
            log.ok(f"built {t} in {took:.0f} s")
        else:
            failed[t] = excerpt(out)
            log.error(f"{t} does not build:\n{escape(failed[t])}", title="build check")
    return failed


def culprits(failed: dict[str, str], commits: list, chain: set[str]) -> set[str]:
    """Shas of the commits that touch a failed target."""
    shas = set()
    for t in failed:
        if t in ("olddefconfig", "prepare"):
            shas |= {c.sha for c in commits if any(p.endswith(("Kconfig", "Makefile")) or p.startswith("include/") for p in c.paths)}
        elif t.endswith(".dtb"):
            shas |= {c.sha for c in commits if any(p in chain for p in c.paths)}
        elif t.endswith("/"):
            shas |= {c.sha for c in commits if any(p.startswith(t) for p in c.paths)}
        else:
            src = t[:-2]
            shas |= {c.sha for c in commits if any(p.startswith(src + ".") for p in c.paths)}
    return shas
