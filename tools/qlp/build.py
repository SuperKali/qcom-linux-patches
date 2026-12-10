"""Compile what a set of backports touches, with our full kernel config. Proof that they build on our base."""

from __future__ import annotations

import os
import platform
import pwd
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


def native() -> bool:
    """An arm64 host, such as the ubuntu-24.04-arm runner, builds with its own gcc."""
    return platform.machine() in ("aarch64", "arm64")


def available() -> bool:
    return native() or shutil.which(f"{CROSS}gcc") is not None


def _cross() -> dict:
    return {} if native() else {"CROSS_COMPILE": CROSS}


# Variables make may see from our environment. Kernel trees hold third-party code, so tokens and keys never pass.
SAFE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR")
SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASSW|CREDENTIAL", re.I)


def build_user() -> str | None:
    """Unprivileged user that runs make, set in CI where the runner user has passwordless sudo."""
    return os.environ.get("QLP_BUILD_USER") or None


def clean_env(extra: dict | None = None) -> dict:
    """Environment for make: the allowlist, CCACHE_* and extra, minus anything named like a secret."""
    env = {k: os.environ[k] for k in SAFE_ENV if k in os.environ}
    env.update({k: v for k, v in os.environ.items() if k.startswith("CCACHE_")})
    env.update(extra or {})
    user = build_user()
    if user:
        env.pop("TMPDIR", None)  # ours may not be writable by the build user
        try:
            env["HOME"] = pwd.getpwnam(user).pw_dir
        except KeyError:
            env["HOME"] = "/nonexistent"
    return {k: v for k, v in env.items() if not SECRET_NAME.search(k)}


def untrusted_cmd(*argv: str, env: dict | None = None) -> list[str]:
    """A program built from or driven by third-party trees, run as QLP_BUILD_USER with only env when that is set."""
    user = build_user()
    if not user:
        return list(argv)
    env = clean_env() if env is None else env
    return ["sudo", "-n", "-u", user, "-H", "--", "env", "-i", *(f"{k}={v}" for k, v in env.items()), *argv]


def make_cmd(*args: str, env: dict | None = None) -> list[str]:
    return untrusted_cmd("make", *args, env=env)


def olddefconfig(work: Path, text: str | None = None) -> dict[str, str]:
    """Expand a config with olddefconfig for arm64, with the compiler the build uses (gcc cross, else clang), since
    some symbols depend on the toolchain. text replaces .config first. Returns the expanded config."""
    if text is not None:
        (work / ".config").write_text(text)
    cross = [f"{k}={v}" for k, v in _cross().items()] if available() else (["LLVM=1"] if shutil.which("clang") else [])
    r = subprocess.run(make_cmd("-s", "ARCH=arm64", *cross, "olddefconfig"), cwd=work, stdin=subprocess.DEVNULL, env=clean_env(),
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise RuntimeError(f"olddefconfig failed: {r.stderr.strip()[-300:]}")
    return evidence.load_config(work / ".config")


def _env(work: Path) -> dict:
    extra = {"ARCH": "arm64", **_cross(), "KBUILD_BUILD_TIMESTAMP": "qlp", "KBUILD_BUILD_USER": "qlp",
             "KBUILD_BUILD_HOST": "qlp"}
    if shutil.which("ccache"):
        extra.update({"CCACHE_DIR": str(CACHE / "ccache"), "CCACHE_BASEDIR": str(work), "CCACHE_NOHASHDIR": "1",
                      "CCACHE_COMPILERCHECK": "content", "CCACHE_MAXSIZE": "1G"})
    return clean_env(extra)


def _toolchain() -> list[str]:
    """make variables for the compiler: the aarch64 gcc cross compiler Armbian uses, clang when only that is installed."""
    ccache = "ccache " if shutil.which("ccache") else ""
    if available():
        return [f"CC={ccache}{'' if native() else CROSS}gcc"] if ccache else []
    if shutil.which("clang") and shutil.which("ld.lld"):
        return ["LLVM=1"] + ([f"CC={ccache}clang"] if ccache else [])
    raise RuntimeError(f"no arm64 compiler: install {CROSS}gcc, or clang and lld")


def _make(work: Path, *targets: str, timeout: int = 1800) -> tuple[bool, str, float]:
    start = time.monotonic()
    cc = _toolchain()
    env = _env(work)
    if "LLVM=1" in cc:
        env.pop("CROSS_COMPILE", None)
    r = subprocess.run(make_cmd(f"-j{os.cpu_count() or 2}", *cc, *targets, env=env), cwd=work, stdin=subprocess.DEVNULL, env=env, capture_output=True,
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


def full(work: Path, timeout: int = 7200, deb: Path | None = None, version: str = "") -> tuple[bool, str, float]:
    """The whole kernel the way a board gets it: Image, modules and device trees, with the .config in work. With deb,
    make bindeb-pkg builds the same and the linux-image and linux-headers packages are moved there."""
    if deb is None:
        return _make(work, "Image", "modules", "dtbs", timeout=timeout)
    for old in work.parent.glob("*.deb"):
        old.unlink()
    # -d: the kernel only skips the build dependency check for source packages, and make already has what it needs
    ok, output, secs = _make(work, "bindeb-pkg", f"LOCALVERSION={version}", "KDEB_SOURCENAME=linux-qlp", "DPKG_FLAGS=-d",
                             timeout=timeout)
    if ok:
        deb.mkdir(parents=True, exist_ok=True)
        for f in work.parent.glob("*.deb"):
            if f.name.startswith(("linux-image-", "linux-headers-")) and "-dbg_" not in f.name:
                shutil.move(str(f), deb / f.name)
            else:
                f.unlink()
    return ok, output, secs
