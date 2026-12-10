"""Hardware profile of a board for the AI: enabled device tree nodes (automatic) plus the curated
component list in families/<family>/boards/<board>.yaml (from schematics, datasheets and wikis)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

from . import build
from .layout import FAMILIES_DIR

NODE_OPEN = re.compile(r"^\s*(?:[\w-]+:\s*)*([\w,.@+-]+|/)\s*\{\s*$")
PROP = re.compile(r'^\s*(compatible|status)\s*=\s*(.+);\s*$')
STR = re.compile(r'"([^"]*)"')
# Generic compatibles that say nothing about the hardware on the board.
GENERIC = re.compile(r"^(simple-bus|simple-mfd|syscon|fixed-clock|fixed-factor-clock|regulator-fixed|regulator-gpio|"
                     r"gpio-keys|gpio-leds|pwm-leds|shared-dma-pool|arm,|operating-points|opp-|cache|memory|"
                     r"usb-c-connector|usb-a-connector|audio-graph-card|simple-audio-card|regulator-output|domain-idle-state|"
                     r"nvmem-reboot-mode|syscon-reboot|psci)")


def build_dtb(work: Path, dtb: str) -> Path | None:
    """Compile one board dtb in a configured kernel tree and return its path."""
    r = subprocess.run(build.make_cmd("-s", "ARCH=arm64", dtb), cwd=work, stdin=subprocess.DEVNULL, env=build.clean_env(), capture_output=True,
                       text=True, timeout=600)
    out = work / "arch/arm64/boot/dts" / dtb
    return out if r.returncode == 0 and out.exists() else None


def enabled_nodes(work: Path, dtb_path: Path) -> list[tuple[str, list[str]]]:
    """(node path, compatibles) for every node that is enabled, with all its parents enabled."""
    dtc = work / "scripts/dtc/dtc"
    text = subprocess.run(build.untrusted_cmd(str(dtc), "-q", "-I", "dtb", "-O", "dts", str(dtb_path)), env=build.clean_env(),
                          capture_output=True, text=True).stdout  # dtc is built from the tree, so it is third-party code
    stack: list[dict] = []
    out: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        m = NODE_OPEN.match(line)
        if m:
            parent_on = stack[-1]["on"] if stack else True
            stack.append({"name": m.group(1), "compat": [], "on": parent_on})
            continue
        if line.strip() == "};" and stack:
            node = stack.pop()
            if node["on"] and node["compat"]:
                path = "/".join(n["name"] for n in stack[1:] + [node]) or "/"
                out.append((path, node["compat"]))
            continue
        p = PROP.match(line)
        if p and stack:
            values = STR.findall(p.group(2))
            if p.group(1) == "compatible":
                stack[-1]["compat"] = values
            elif values and values[0] not in ("okay", "ok"):
                stack[-1]["on"] = False
    return out


def summarize_dt(nodes: list[tuple[str, list[str]]]) -> list[str]:
    external, soc = [], set()
    for path, compat in nodes:
        main = compat[0]
        if GENERIC.match(main) or path == "/":
            continue
        if main.startswith("qcom,"):
            soc.add(main.split(",", 1)[1])
        else:
            parent = path.rsplit("/", 2)[-2] if path.count("/") >= 1 else ""
            external.append(f"{main} on {parent.split('@')[0] or 'root'}")
    lines = []
    if external:
        lines.append("external chips enabled in our device tree: " + ", ".join(dict.fromkeys(external)))
    if soc:
        lines.append("SoC blocks enabled: " + ", ".join(sorted(soc)))
    return lines


def _cut(text: str, n: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "..."


def curated(family: str, board: str) -> list[str]:
    path = FAMILIES_DIR / family / "boards" / f"{board}.yaml"
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text()) or {}
    lines = []
    for c in data.get("components", []):
        bits = [f"{c.get('role', '?')}: {c.get('part', '?')}"]
        if c.get("bus"):
            bits.append(f"on {c['bus']}")
        if c.get("linux"):
            bits.append(f"[{_cut(c['linux'], 110)}]")
        if c.get("notes"):
            bits.append(f"({_cut(c['notes'], 90)})")
        lines.append(" ".join(bits))
    return lines


def board_profile(family: str, board: dict, work: Path | None) -> str:
    """Text block for one board: curated components first, then what the device tree enables."""
    parts = [f"{board['title']} ({board['dtb']})"]
    cur = curated(family, board["name"])
    if cur:
        parts.append("components (from schematics and docs):")
        parts += [f"  - {l}" for l in cur]
    if work is not None:
        dtb = build_dtb(work, board["dtb"])
        if dtb:
            parts += [f"  {l}" for l in summarize_dt(enabled_nodes(work, dtb))]
    return "\n".join(parts)
