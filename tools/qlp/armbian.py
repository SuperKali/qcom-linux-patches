"""Read-only access to an armbian/build git repository at a given ref."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

CONF_VARS = ("KERNELBRANCH", "KERNELSOURCE", "KERNEL_MAJOR_MINOR", "KERNELPATCHDIR", "LINUXCONFIG", "BOOTPATCHDIR", "BOOTSOURCE", "BOOTBRANCH")

_ASSIGN = re.compile(r"""^\s*(?:declare\s+-g(?:\s+-i)?\s+)?([A-Z_][A-Z0-9_]*)=(["']?)(.*?)\2\s*(?:#.*)?$""")
_CASE_LABEL = re.compile(r"^\s*([a-z0-9_-]+(?:\s*\|\s*[a-z0-9_-]+)*)\s*\)\s*$")
_DEFAULT_EXPR = re.compile(r'^\$\{([A-Z_]+):-"?([^"}]*)"?\}$')


class ArmbianRepo:
    def __init__(self, path: str | Path, ref: str):
        self.path = Path(path)
        self.ref = ref
        self.sha = self._git("rev-parse", f"{ref}^{{commit}}").strip()

    def _git(self, *args: str, binary: bool = False):
        out = subprocess.run(["git", "-C", str(self.path), *args], check=True, capture_output=True)
        return out.stdout if binary else out.stdout.decode()

    def show(self, path: str) -> bytes:
        return self._git("show", f"{self.sha}:{path}", binary=True)

    def exists(self, path: str) -> bool:
        r = subprocess.run(["git", "-C", str(self.path), "cat-file", "-e", f"{self.sha}:{path}"], capture_output=True)
        return r.returncode == 0

    def ls_files(self, prefix: str) -> list[str]:
        """Files under prefix (recursive), paths relative to prefix."""
        prefix = prefix.rstrip("/") + "/"
        out = self._git("ls-tree", "-r", "-z", "--name-only", self.sha, "--", prefix)
        return sorted(p[len(prefix):] for p in out.split("\0") if p)

    def file_mode(self, path: str) -> str:
        out = self._git("ls-tree", self.sha, "--", path).split()
        return out[0] if out else ""


@dataclass
class FamilyConf:
    linuxfamily: str
    globals: dict[str, str] = field(default_factory=dict)
    branches: dict[str, dict[str, str]] = field(default_factory=dict)

    def resolve(self, branch: str) -> dict[str, str]:
        """Effective variables for a BRANCH, with the defaults of config/sources/common.conf."""
        v = {**self.globals, **self.branches.get(branch, {})}
        v = {k: _expand(val, {**v, "LINUXFAMILY": self.linuxfamily, "BRANCH": branch}) for k, val in v.items()}
        if not v.get("KERNELPATCHDIR"):
            v["KERNELPATCHDIR"] = f"archive/{self.linuxfamily}-{v.get('KERNEL_MAJOR_MINOR', '')}"
        if not v.get("LINUXCONFIG"):
            v["LINUXCONFIG"] = f"linux-{self.linuxfamily}-{branch}"
        return v


def _expand(value: str, env: dict[str, str]) -> str:
    m = _DEFAULT_EXPR.match(value)
    if m:
        return m.group(2)
    return re.sub(r"\$\{([A-Z_]+)\}|\$([A-Z_]+)", lambda x: env.get(x.group(1) or x.group(2), ""), value)


def parse_family_conf(text: str) -> FamilyConf:
    """Minimal parser for the case "$BRANCH" layout used by Armbian family confs."""
    linuxfamily = ""
    globals_: dict[str, str] = {}
    branches: dict[str, dict[str, str]] = {}
    depth_case = 0
    in_branch_case = False
    labels: list[str] = []
    in_function = 0
    for raw in text.splitlines():
        line = raw.split("#", 1)[0] if not raw.lstrip().startswith("declare") else raw
        stripped = line.strip()
        if re.match(r"^(function\s+\w+|\w+\s*\(\)\s*)\s*\{?\s*$", stripped):
            in_function += 1
            continue
        if in_function:
            in_function += stripped.count("{") - stripped.count("}")
            if stripped == "}" and in_function <= 1:
                in_function = 0
            continue
        if re.match(r'^case\s+"?\$\{?BRANCH\}?"?\s+in', stripped):
            in_branch_case = True
            depth_case = 1
            continue
        if in_branch_case:
            if stripped.startswith("case "):
                depth_case += 1
            elif stripped == "esac":
                depth_case -= 1
                if depth_case == 0:
                    in_branch_case = False
                    labels = []
                continue
            lab = _CASE_LABEL.match(stripped)
            if lab and depth_case == 1:
                labels = [x.strip() for x in lab.group(1).split("|")]
                continue
            if stripped == ";;":
                labels = []
                continue
            m = _ASSIGN.match(raw)
            if m and labels and m.group(1) in CONF_VARS:
                for lb in labels:
                    branches.setdefault(lb, {})[m.group(1)] = m.group(3)
            continue
        m = _ASSIGN.match(raw)
        if m:
            name, val = m.group(1), m.group(3)
            if name == "LINUXFAMILY":
                linuxfamily = val
            elif name in CONF_VARS:
                globals_[name] = val
    return FamilyConf(linuxfamily=linuxfamily, globals=globals_, branches=branches)
