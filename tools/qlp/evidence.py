"""Deterministic evidence for a candidate commit: is the code built in our kernel, does it touch our
board device tree, does it fix something we carry. Costs no tokens and runs before any AI call."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

ASSIGN = re.compile(r"^\s*([A-Za-z0-9_.$()-]+?)\s*[:+]?=\s*(.*)$")
CONFIG_VAR = re.compile(r"^(?:obj|[A-Za-z0-9_-]+)-\$\((CONFIG_[A-Z0-9_]+)\)$")
FIXES = re.compile(r"^Fixes:\s*([0-9a-f]{8,40})\s*\(\"(.+)\"\)", re.M)
CODE_EXT = (".c", ".S")


@dataclass
class Evidence:
    built: list[str] = field(default_factory=list)      # files compiled in our config, with the symbol
    not_built: list[str] = field(default_factory=list)  # files whose symbol is off
    board_dt: list[str] = field(default_factory=list)   # files in our board DT chain
    other_dt: list[str] = field(default_factory=list)   # device trees of other boards
    fixes: list[str] = field(default_factory=list)      # "Fixes:" subjects that match a patch we carry
    unknown: list[str] = field(default_factory=list)    # headers, Kconfig, docs and anything not resolved

    def verdict(self) -> tuple[str, str]:
        """skip when nothing touches code we build or our device tree, else assess."""
        if self.fixes:
            return "assess", f"fixes {self.fixes[0]}"
        if self.built or self.board_dt:
            return "assess", (f"builds {self.built[0]}" if self.built else f"touches {self.board_dt[0]}")
        if self.not_built and not self.unknown:
            return "skip", f"not built in our config: {self.not_built[0]}"
        if self.other_dt and not (self.unknown or self.not_built):
            return "skip", f"device tree of another board: {self.other_dt[0]}"
        if self.not_built or self.other_dt:
            return "assess", "only headers or docs besides code we do not build"
        return "assess", "no build or device tree evidence"

    def summary(self) -> str:
        parts = []
        for label, items in (("built", self.built), ("not built", self.not_built), ("our DT", self.board_dt),
                             ("other DT", self.other_dt), ("fixes", self.fixes), ("other", self.unknown)):
            if items:
                parts.append(f"{label}: {', '.join(items[:4])}{' ...' if len(items) > 4 else ''}")
        return "; ".join(parts) or "none"


def load_config(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        m = re.match(r"^(CONFIG_[A-Z0-9_]+)=(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _makefile_vars(path: Path) -> list[tuple[str, list[str]]]:
    text = path.read_text(errors="replace").replace("\\\n", " ")
    out = []
    for line in text.splitlines():
        m = ASSIGN.match(line)
        if m and not line.lstrip().startswith("#"):
            out.append((m.group(1).strip(), m.group(2).split()))
    return out


def _makefile(dir_: Path) -> Path | None:
    for name in ("Kbuild", "Makefile"):
        if (dir_ / name).exists():
            return dir_ / name
    return None


def _on(config: dict[str, str], sym: str) -> bool:
    return config.get(sym) in ("y", "m")


def _module_built(tree: Path, mk: Path, anc: Path, module: str, config: dict[str, str], depth: int) -> tuple[bool | None, str]:
    """A composite object is built through module.o, or pulled into another list as $(module-y)."""
    refs = {f"$({module}-y)", f"$({module}-m)", f"$({module}-objs)"}
    for var, objs in _makefile_vars(mk):
        if refs & set(objs):
            cfg = CONFIG_VAR.match(var)
            if cfg and not _on(config, cfg.group(1)):
                return False, cfg.group(1)
            if var.startswith("obj-"):
                return (True, cfg.group(1) if cfg else "") if str(anc) in ("", ".") else is_built(tree, f"{anc}/", config, depth + 1)
            parent = re.sub(r"-(y|m|objs|\$\(CONFIG_[A-Z0-9_]+\))$", "", var)
            if parent != module:
                return _module_built(tree, mk, anc, parent, config, depth + 1)
    return is_built(tree, str(anc / f"{module}.c"), config, depth)


def is_built(tree: Path, rel: str, config: dict[str, str], depth: int = 0) -> tuple[bool | None, str]:
    """Whether a .c/.S file or a directory/ is compiled with this full .config.
    Returns (built, deciding symbol), or (None, "") when the Makefiles cannot tell."""
    if depth > 15:
        return None, ""
    path = Path(rel.rstrip("/"))
    is_dir = rel.endswith("/")
    leaf = path.name + "/" if is_dir else path.with_suffix(".o").name
    # A Makefile can name the object with a subdirectory prefix (drm/msm: msm-y += dp/dp_ctrl.o).
    for anc in [path.parent, *path.parent.parents]:
        mk = _makefile(tree / anc)
        if mk is None:
            continue
        token = str(path.relative_to(anc)) if str(anc) != "." else str(path)
        token = token + "/" if is_dir else str(Path(token).with_suffix(".o"))
        if token == leaf and anc != path.parent:
            continue
        hits = [(var, objs) for var, objs in _makefile_vars(mk) if token in objs]
        if not hits:
            if anc == path.parent:
                continue
            continue
        answers: list[tuple[bool | None, str]] = []
        for var, _ in hits:
            cfg = CONFIG_VAR.match(var)
            sym = cfg.group(1) if cfg else ""
            if sym and not _on(config, sym):
                answers.append((False, sym))
                continue
            if var.startswith("obj-") and (var in ("obj-y", "obj-m") or cfg):
                up = (True, "") if str(anc) in ("", ".") else is_built(tree, f"{anc}/", config, depth + 1)
            elif not var.startswith("obj-"):
                module = re.sub(r"-(y|m|objs|\$\(CONFIG_[A-Z0-9_]+\))$", "", var)
                up = _module_built(tree, mk, anc, module, config, depth + 1)
            else:
                continue
            answers.append((up[0], sym or up[1]))
        if any(a[0] for a in answers):
            return True, next(a[1] for a in answers if a[0])
        if answers and all(a[0] is False for a in answers):
            return False, answers[0][1]
        return None, ""
    return None, ""


def collect(paths: list[str], message: str, tree: Path, config: dict[str, str], board_dt: set[str],
            our_subjects: set[str], norm) -> Evidence:
    ev = Evidence()
    stems = {Path(b).stem for b in board_dt if b.endswith(".dts")}
    for p in paths:
        if p.startswith("arch/arm64/boot/dts/"):
            ours = p in board_dt or any(Path(p).name.startswith(f"{s}-") for s in stems)  # an overlay of our board
            (ev.board_dt if ours else ev.other_dt).append(p)
        elif p.endswith(CODE_EXT):
            built, sym = is_built(tree, p, config)
            if built is None:
                ev.unknown.append(p)
            elif built:
                ev.built.append(f"{p} ({sym})" if sym else p)
            else:
                ev.not_built.append(f"{p} ({sym} off)")
        else:
            ev.unknown.append(p)
    for _, subject in FIXES.findall(message):
        if norm(subject) in our_subjects:
            ev.fixes.append(subject)
    return ev
