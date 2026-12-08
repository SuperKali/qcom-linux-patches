"""Pull request labels: one definition, synced to GitHub with `qlp labels`."""

from __future__ import annotations

import subprocess

from .layout import all_families, load_family

# name -> (color, description). Colors are grouped: kind blue/violet, family amber, target slate,
# source green, review state red/violet, risk traffic light.
STATIC = {
    "backport": ("1f6feb", "New commits from a vendor or upstream tree"),
    "bump": ("5a32a3", "Kernel base moves to a newer release"),
    "overlay": ("0969da", "Device tree overlay changes"),
    "fixes": ("cf222e", "Fixes for patches we already carry"),
    "drop": ("57606a", "Patches proposed for removal, already upstream or obsolete"),
    "armbian-import": ("8c959f", "Changes made directly in armbian/build, imported here"),
    "upstream-status": ("6639ba", "Weekly upstream status of the carried patches"),
    "target: edge": ("424a53", "Armbian edge branch"),
    "target: vendor": ("424a53", "Armbian vendor branch"),
    "target: u-boot": ("424a53", "U-Boot patches"),
    "source: radxa": ("1a7f37", "radxa/kernel"),
    "source: arduino": ("1a7f37", "arduino/linux-qcom"),
    "source: rocknix": ("1a7f37", "ROCKNIX SM8750 patches"),
    "source: overlays": ("1a7f37", "Radxa or Arduino overlay trees"),
    "source: stable": ("1a7f37", "Linux stable"),
    "source: mainline": ("1a7f37", "Linux mainline, next or maintainer trees"),
    "source: lore": ("1a7f37", "Series posted on the kernel mailing lists"),
    "needs-human": ("b60205", "A conflict or check the bot could not settle"),
    "ai-resolved": ("8250df", "Conflict resolved by the AI, read the notes before merging"),
    "ai-picked": ("a475f9", "Commit chosen by the AI relevance triage"),
    "deferred": ("d4c5f9", "AI quota or rate limit reached, retried on the next run"),
    "risk: high": ("d1242f", "Locking, power, IRQ, memory or boot path changes"),
    "risk: medium": ("bf8700", "Driver logic changes"),
    "risk: low": ("2da44e", "Device tree, docs or cosmetic changes"),
    "bot": ("ededed", "Opened by qlp"),
    "housekeeping": ("ededed", "Maintainer decisions and README refresh recorded by the bot"),
    "superseded": ("8c959f", "Closed by the bot, replaced by another pull request or no longer needed"),
}


def definitions() -> dict[str, tuple[str, str]]:
    labels = dict(STATIC)
    for fam in all_families():
        boards = ", ".join(b["title"] for b in load_family(fam).get("boards", []))
        labels[f"family: {fam}"] = ("d4a72c", boards or fam)
    return labels


def labels_for(kind: str, family: str, target: str, sources: set[str], states: set[str] = frozenset(),
               risk: str | None = None) -> list[str]:
    """Labels for one bot PR. Unknown names raise, so a typo never creates a stray label."""
    names = ["bot", kind, f"family: {family}", f"target: {target}"]
    names += [f"source: {s}" for s in sorted(sources)]
    names += sorted(states)
    if risk:
        names.append(f"risk: {risk}")
    known = definitions()
    bad = [n for n in names if n not in known]
    if bad:
        raise KeyError(f"unknown labels: {', '.join(bad)}")
    return names


def sync(repo: str, dry_run: bool = False) -> list[str]:
    """Create or update every label. Existing labels not defined here are left alone."""
    done = []
    for name, (color, desc) in definitions().items():
        cmd = ["gh", "label", "create", name, "--color", color, "--description", desc, "--force", "-R", repo]
        if not dry_run:
            subprocess.run(cmd, check=True, capture_output=True)
        done.append(name)
    return done
