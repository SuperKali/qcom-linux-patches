"""Patch directory sources (ROCKNIX): turn a folder of .patch files into a commit range like a vendor branch.

ROCKNIX applies its shared patch folders and then the device folder on a kernel.org release. We do the same
on that release in a worktree of the kernel cache: the shared folders become the base commit, each device
patch becomes one commit. From there the tracker treats the range like any vendor branch.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import log
from .gitops import KERNEL_GIT, fetch_base, git, worktree
from .layout import REPO_ROOT

CACHE = REPO_ROOT / ".cache" / "patchdir"
FILE_TRAILER = "ROCKNIX-file"
IDENTITY = {"GIT_AUTHOR_NAME": "ROCKNIX", "GIT_AUTHOR_EMAIL": "noreply@rocknix.org",
            "GIT_COMMITTER_NAME": "qlp", "GIT_COMMITTER_EMAIL": "qlp@localhost",
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000"}
# fixed dates and messages keep the synthetic shas equal between runs, so caches and decisions keep matching


@dataclass
class PatchRange:
    base: str                 # commit with the release and the shared folders
    tip: str                  # last device patch
    label: str                # for logs and the PR, for example "next@4cce9df15c on v7.2"
    commit: str               # upstream repository commit the files come from
    release: str              # kernel.org tag the folder targets
    files: dict[str, str] = field(default_factory=dict)      # local sha -> file name
    urls: dict[str, str] = field(default_factory=dict)       # local sha -> link to the file upstream
    file_urls: dict[str, str] = field(default_factory=dict)  # file name -> link to the file upstream
    failed: dict[str, str] = field(default_factory=dict)     # file name -> why it does not apply
    shared_failed: list[str] = field(default_factory=list)


def diff_body(text: str) -> str:
    """The diff part of a patch: from the first file header, without index lines and the trailing signature.
    Message, mail headers, diffstat and the Armbian footer are format, not change."""
    start = text.find("diff --git ")
    if start < 0:
        start = text.find("--- a/")
    lines = text[max(start, 0):].splitlines()
    out = []
    for l in lines:
        if l.rstrip() == "--":  # git or Armbian signature: the rest is not diff
            break
        if not l.startswith("index "):
            out.append(l)
    return "\n".join(out)


def change_id(text: str) -> str:
    """Hash of the added and removed lines only: equal for the same change rebased onto other context."""
    body = [l for l in diff_body(text).splitlines() if l.startswith(("+", "-")) and not l.startswith(("+++", "---"))]
    return hashlib.sha1("\n".join(body).encode()).hexdigest() if body else ""


def sync(repo: str, ref: str, paths: list[str], name: str) -> tuple[Path, str]:
    """Sparse, blobless clone of only the folders we read. Returns the checkout and its commit."""
    dest = CACHE / name
    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "-q", "--depth=1", "--filter=blob:none", "--sparse", "-b", ref, repo, str(dest))
    else:
        git("fetch", "-q", "--depth=1", "origin", ref, cwd=dest)
        git("reset", "-q", "--hard", "FETCH_HEAD", cwd=dest)
    git("sparse-checkout", "set", *paths, cwd=dest)
    return dest, git("rev-parse", "HEAD", cwd=dest)


def rocknix_release(package_mk: str, device: str) -> str | None:
    """The kernel.org version ROCKNIX builds for a device, from the case block in packages/linux/package.mk."""
    block = None
    for line in package_mk.splitlines():
        head = re.match(r"^\s*([A-Za-z0-9_|*]+)\)\s*$", line)
        if head:
            block = device in head.group(1).split("|")
            continue
        m = re.match(r'^\s*PKG_VERSION="([0-9][0-9.]*)"', line)
        if block and m:
            return m.group(1)
    return None


def _tag(version: str) -> str:
    parts = version.split(".")
    return "v" + ".".join(parts[:2] if len(parts) > 2 and parts[2] == "0" else parts)


def _apply(work: Path, patch: Path) -> str:
    """Apply like the ROCKNIX build does, GNU patch with fuzz. Returns an empty string or the reason it failed."""
    r = subprocess.run(["git", "apply", "--index", "-p1", str(patch)], cwd=work, capture_output=True, text=True)
    if r.returncode == 0:
        return ""
    r = subprocess.run(["patch", "-p1", "--batch", "-N", "-F3", "--no-backup-if-mismatch", "-i", str(patch)],
                       cwd=work, capture_output=True, text=True)
    if r.returncode == 0:
        git("add", "-A", cwd=work)
        return ""
    git("reset", "-q", "--hard", cwd=work)
    git("clean", "-q", "-fd", cwd=work)
    lines = [l for l in (r.stdout + r.stderr).splitlines() if "FAILED" in l or "can't find" in l or "No file" in l]
    return (lines[0] if lines else "patch failed").strip()[:160]


def _message(patch: Path) -> tuple[str, str, str, str, str]:
    """Subject, body, author name, author email from the mail headers, or from the file name when there are none."""
    r = subprocess.run(["git", "mailinfo", os.devnull, os.devnull], input=patch.read_bytes(), capture_output=True)
    info = dict(l.split(": ", 1) for l in r.stdout.decode(errors="replace").splitlines() if ": " in l)
    subject = info.get("Subject", "").strip()
    if not subject:
        stem = re.sub(r"^[0-9]+[a-z]?[-_]", "", patch.stem)
        subject = stem.replace("--", ": ").replace("-", " ").replace("_", " ").strip()
    text = patch.read_text(errors="replace")
    head = text.split("\n---\n", 1)[0] if "\n---\n" in text else ""
    body = head.split("\n\n", 1)[1].strip() if "\n\n" in head and info.get("Subject") else ""
    return subject, body, info.get("Author", "").strip(), info.get("Email", "").strip(), info.get("Date", "").strip()


def build(source: dict, family: str) -> PatchRange:
    """Commit range for a patch-dir source on the release it targets."""
    path = source["path"]
    shared = source.get("shared", [])
    mk = source.get("version_file", "")
    checkout, commit = sync(source["repo"], source.get("ref", "main"), [path, *shared, *([str(Path(mk).parent)] if mk else [])],
                            f"{family}-{source['id']}")
    version = source.get("release")
    if not version and mk:
        version = rocknix_release((checkout / mk).read_text(errors="replace"), source["device"])
    if not version:
        raise RuntimeError(f"cannot tell which kernel {source['id']} builds for {family}, set release in family.yaml")
    tag = _tag(version)
    release_sha = fetch_base(None, f"tag:{tag}")
    work = worktree(f"patchdir-{family}", release_sha)
    env = {**os.environ, **IDENTITY}
    shared_failed = []
    for folder in shared:
        for p in sorted((checkout / folder.replace("{version}", ".".join(version.split(".")[:2]))).glob("*.patch")):
            if _apply(work, p):  # a failed patch resets to HEAD, so each applied one is committed first
                shared_failed.append(p.name)
            elif git("status", "--porcelain", cwd=work):
                subprocess.run(["git", "commit", "-q", "--no-verify", "-m", f"{source['id']} shared: {p.name}"], cwd=work,
                               check=True, env=env)
    base = git("rev-parse", "HEAD", cwd=work)
    rng = PatchRange(base=base, tip=base, label=f"{source.get('ref', 'main')}@{commit[:10]} on {tag}", commit=commit,
                     release=tag, shared_failed=shared_failed)
    web = source["repo"].removesuffix(".git")
    for p in sorted((checkout / path).glob("*.patch")):
        url = f"{web}/blob/{commit}/{path}/{p.name}"
        rng.file_urls[p.name] = url
        why = _apply(work, p)
        if why:
            rng.failed[p.name] = why
            continue
        if not git("status", "--porcelain", cwd=work):
            rng.failed[p.name] = f"changes nothing on {tag}"
            continue
        subject, body, name, email, date = _message(p)
        stable = f"{web}/blob/{source.get('ref', 'main')}/{path}/{p.name}"  # no commit in the message, see IDENTITY
        msg = "\n\n".join(x for x in (subject, body, f"Link: {stable}\n{FILE_TRAILER}: {p.name}") if x)
        e = {**env, **({"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email} if name and email else {})}
        if date:
            e["GIT_AUTHOR_DATE"] = date
        subprocess.run(["git", "commit", "-q", "--no-verify", "-F", "-"], input=msg, text=True, cwd=work, check=True, env=e)
        sha = git("rev-parse", "HEAD", cwd=work)
        rng.files[sha], rng.urls[sha] = p.name, url
    rng.tip = git("rev-parse", "HEAD", cwd=work)
    git("-C", str(KERNEL_GIT), "update-ref", f"refs/qlp/patchdir/{family}", rng.tip)
    log.ok(f"{len(rng.files)} {source['id']} patches applied on {tag}, {len(rng.failed)} do not apply"
           + (f", {len(shared_failed)} shared patches skipped" if shared_failed else ""))
    return rng
