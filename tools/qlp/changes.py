"""Decide which Verify jobs a change needs, from the list of changed files."""

from __future__ import annotations

import subprocess

from .importer import load_lock
from .layout import REPO_ROOT, all_families

# A change here can alter how every series applies, so all targets are checked.
APPLY_TOOLING = ("tools/qlp/apply.py", "tools/qlp/gitops.py", "tools/qlp/layout.py", "tools/qlp/vendor_armbian/",
                 "requirements.txt", ".github/workflows/verify.yml")
TESTED = ("tools/", "tests/", "families/", "requirements.txt", ".github/workflows/verify.yml", ".github/CODEOWNERS")
LINTED = ("README.md", "CONTRIBUTING.md", "tools/qlp/ai/prompts/", "tools/qlp/prose.py")


def changed_files(base: str | None, head: str) -> list[str] | None:
    """None means unknown (new branch, manual run): check everything."""
    if not base or set(base) == {"0"}:
        return None
    r = subprocess.run(["git", "diff", "--name-only", f"{base}...{head}"], cwd=REPO_ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        r = subprocess.run(["git", "diff", "--name-only", base, head], cwd=REPO_ROOT, capture_output=True, text=True)
    return r.stdout.split() if r.returncode == 0 else None


def plan(files: list[str] | None) -> dict:
    targets = [{"family": f, "target": t} for f in all_families() for t in load_lock(f)["targets"]]
    targets += [{"family": f, "target": "u-boot"} for f in all_families() if load_lock(f).get("uboot")]
    def touched(fam: str, tgt: str) -> bool:
        own = (f"families/{fam}/u-boot/" if tgt == "u-boot" else f"families/{fam}/targets/{tgt}/",
               f"families/{fam}/family.yaml", f"families/{fam}/armbian.lock.yaml", f"families/{fam}/base.yaml")
        return files is None or any(f.startswith(own) for f in files)

    own = [t for t in targets if touched(t["family"], t["target"])]
    apply = targets if files is None or any(f.startswith(APPLY_TOOLING) for f in files) else own
    return {
        "apply": apply,
        # compile what changed, only for targets whose own patches or config changed, never for a tooling change
        "build": [t for t in own if t["target"] != "u-boot"],
        "tests": files is None or any(f.startswith(TESTED) for f in files),
        "lint": files is None or any(f.startswith(LINTED) or (f.startswith("docs/") and f.endswith(".md")) for f in files),
        "files": len(files) if files is not None else "all",
    }


def matrix() -> dict:
    """The Track jobs: every kernel target of every family, and the families whose U-Boot branch is checked."""
    track = [{"family": f, "target": t} for f in all_families() for t in load_lock(f)["targets"]]
    return {"track": track, "jobs": len(track), "uboot": [f for f in all_families() if load_lock(f).get("uboot")]}
