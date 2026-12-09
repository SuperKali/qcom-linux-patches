"""qlp command line."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .armbian import ArmbianRepo
from .importer import export_family, import_family, load_lock, roundtrip_diff
from .layout import all_families
from . import log
from .report import Report, console

APPLY_NOTE = "Only the family series is applied. Armbian also applies extra driver patches first."


def _families(arg: list[str] | None) -> list[str]:
    fams = arg or all_families()
    unknown = set(fams) - set(all_families())
    if unknown:
        raise SystemExit(f"unknown families: {', '.join(sorted(unknown))}")
    return fams


def cmd_import(a: argparse.Namespace) -> int:
    repo = ArmbianRepo(a.armbian, a.ref)
    r = Report(f"Import from armbian/build {repo.sha[:12]}", ["Family", "Branch", "Base", "Patch dir"])
    for fam in _families(a.family):
        lock = import_family(repo, fam)
        for target, info in lock["targets"].items():
            r.add(fam, target, info["KERNELBRANCH"], info["KERNELPATCHDIR"])
        if lock.get("uboot"):
            r.add(fam, "u-boot", lock["uboot"]["BOOTBRANCH"], lock["uboot"]["BOOTPATCHDIR"])
    r.print()
    return 0


def cmd_export(a: argparse.Namespace) -> int:
    r = Report(f"Export to {a.dest}", ["Family", "Changed files"], right=("Changed files",))
    details: list[str] = []
    moved = []
    for fam in _families(a.family):
        changed = export_family(fam, Path(a.dest))
        r.add(fam, len(changed))
        details += changed
        from .importer import ahead
        lock = load_lock(fam, raw=True)
        moved += [f"{lock['family_conf']}: set KERNELBRANCH=\"{ours}\" for {t} (now {theirs})" for t, (theirs, ours) in ahead(fam, lock).items()]
    r.print()
    for m in moved:
        log.warn(f"the patches are refreshed for a newer base, {m}")
    for c in details:
        console.print(f"  [dim]{c}[/]")
    return 0


def cmd_reconcile(a: argparse.Namespace) -> int:
    from . import reconcile

    results = []
    r = Report("Changes made in armbian/build since the last import", ["Family", "Armbian", "Taken", "Merged", "Conflicts", "Settings"],
               right=("Taken", "Merged", "Conflicts", "Settings"))
    for fam in _families(a.family):
        res = reconcile.family(Path(a.armbian), a.ref, fam)
        if res is None:
            r.add(fam, "same commit", 0, 0, 0, 0)
            continue
        results.append(res)
        n = lambda *acts: sum(1 for c in res.changes if c.action in acts)  # noqa: E731
        r.add(fam, f"{res.base[:10]}..{res.head[:10]}", n("take", "delete"), n("merge"), n("conflict"), len(res.facts))
    r.print()
    for res in results:
        for c in res.changes:
            console.print(f"  [dim]{res.family}[/] {c.action:8} {c.armbian}")
        for f in res.facts:
            console.print(f"  [dim]{res.family}[/] setting  {f}")
    if a.push_url:
        reconcile.open_pr(results, a.push_url)
    elif a.write:
        for res in results:
            reconcile.apply(res)
    return 0


def cmd_check(a: argparse.Namespace) -> int:
    repo = ArmbianRepo(a.armbian, a.ref)
    r = Report(f"Round trip against armbian/build {repo.sha[:12]}", ["Family", "Result", "Differences"], right=("Differences",))
    problems_all: list[str] = []
    for fam in _families(a.family):
        problems = roundtrip_diff(repo, fam)
        r.add(fam, "identical" if not problems else "differs", len(problems))
        problems_all += problems
    r.print()
    for p in problems_all:
        console.print(f"  [red]{p}[/]")
    return 1 if problems_all else 0


def cmd_apply_check(a: argparse.Namespace) -> int:
    from .apply import apply_series
    from .gitops import fetch_base, worktree
    from .layout import FAMILIES_DIR

    cols = ["Target", "Base", "Commit", "Patches", "Applied", "Fuzz", "Failed", "Result"]
    r = Report("Apply check", cols, right=("Patches", "Applied", "Fuzz", "Failed"))
    r.note(APPLY_NOTE)
    issues: list[tuple[str, str, list[str]]] = []
    for fam in _families(a.family):
        lock = load_lock(fam)
        series = [(t, i.get("KERNELSOURCE"), i["KERNELBRANCH"], None) for t, i in lock["targets"].items()]
        if lock.get("uboot"):  # Armbian builds the U-Boot branch tip with these patches on top
            ub = lock["uboot"]
            series.append(("u-boot", ub["BOOTSOURCE"], ub["BOOTBRANCH"], FAMILIES_DIR / fam / "u-boot" / "archive"))
        for target, source, ref, archive in series:
            if a.target and target not in a.target:
                continue
            info = {"KERNELBRANCH": ref}
            folder = f"families/{fam}/u-boot/archive" if archive else f"families/{fam}/targets/{target}/archive"
            with log.group(f"Apply {fam}/{target} on {ref}"):
                log.info(f"fetching {ref} from {source or 'gregkh/linux'}")
                sha = fetch_base(source, ref)
                log.info(f"base {sha[:12]}, applying the series")
                res = apply_series(fam, target, worktree(f"{fam}-{target}", sha), archive)
                for name in res.failed:
                    log.error(f"{name} does not apply on {sha[:12]}", title=f"{fam}/{target}", file=f"{folder}/{name}")
                for name, tags in res.problems.items():
                    if name not in res.failed:
                        log.info(f"{name}: {', '.join(tags)}")
                log.ok(f"{res.applied}/{res.total} applied") if not res.failed else log.warn(f"{len(res.failed)} failed")
            fuzz = sum(1 for t in res.problems.values() if "needs_rebase" in t)
            r.add(f"{fam}/{target}", info["KERNELBRANCH"].partition(":")[2], sha[:12], res.total, res.applied,
                  fuzz, len(res.failed), "fail" if res.failed else ("warn" if fuzz else "ok"))
            issues += [(f"{fam}/{target}", n, t) for n, t in res.problems.items()]
    r.print()
    if issues and a.verbose:
        d = Report("Patches with problems", ["Target", "Patch", "Problems"])
        for tgt, name, tags in issues:
            d.add(tgt, name, ", ".join(tags))
        d.print()
    elif issues:
        console.print("[dim]Run with --verbose to list each patch.[/]")
    return 1 if any({"failed_apply", "missing_file"} & set(t) for _, _, t in issues) else 0


def cmd_docs(a: argparse.Namespace) -> int:
    from .docs import update_codeowners, update_readme

    console.print("README.md updated" if update_readme() else "README.md already up to date")
    console.print(".github/CODEOWNERS updated" if update_codeowners() else ".github/CODEOWNERS already up to date")
    return 0


def cmd_lint_prose(a: argparse.Namespace) -> int:
    from .prose import lint

    bad = 0
    for path in a.files:
        for problem in lint(Path(path).read_text()):
            console.print(f"[red]{path}[/] {problem}")
            bad += 1
    console.print(f"{bad} problems" if bad else "[green]clean[/]")
    return 1 if bad else 0


def cmd_labels(a: argparse.Namespace) -> int:
    from .labels import definitions, sync

    r = Report("Pull request labels", ["Label", "Color", "Description"])
    for name, (color, desc) in definitions().items():
        r.add(name, f"#{color}", desc)
    r.print()
    if a.repo:
        n = len(sync(a.repo, dry_run=a.dry_run))
        console.print(f"{'would sync' if a.dry_run else 'synced'} {n} labels on {a.repo}")
    return 0


def cmd_ai_probe(a: argparse.Namespace) -> int:
    from .ai.config import load_config
    from .aiprobe import run

    cfg = load_config()
    if not cfg.api_key:
        log.error(f"{cfg.api_key_env} is not set")
        return 1
    if a.mcp:
        from .aiprobe import run_mcp
        from .layout import REPO_ROOT

        return run_mcp(cfg, REPO_ROOT)
    if a.tools:
        from .aiprobe import run_tools
        from .layout import REPO_ROOT

        row = run_tools(cfg, REPO_ROOT)
        log.info(f"tools: {row['status']}, {row['turns']} turns, {row['output']} output tokens, {row['seconds']} s")
        log.info(f"lookups: {', '.join(row['lookups']) or 'none'}")
        log.info(f"answer: {row['answer']}")
        return 0 if row["status"] == "ok" and row["lookups"] else 1
    rows = run(cfg)
    t = Report("Reasoning settings compared on the same 5-commit batch",
               ["Variant", "Result", "Output tokens", "Reasoning", "Seconds", "Items"], right=("Output tokens", "Seconds"))
    for r in rows:
        t.add(r["variant"], r["status"], r["output"], r["reasoning"], r["seconds"], f"{r['items']}/5")
    t.print()
    return 0


def cmd_ai(a: argparse.Namespace) -> int:
    from .ai.config import load_config
    from .ai.tasks import TASKS, system_prompt

    cfg = load_config()
    r = Report("AI settings", ["Setting", "Value"])
    for key in ("mode", "api", "base_url", "auth", "model", "max_calls_per_run", "max_calls_per_window", "window_hours", "max_prompt_kb",
                "context_lines", "context_lines_retry", "prompt_cache", "summaries", "prompt_version", "run_cap"):
        r.add(key, getattr(cfg, key))
    for name in ("triage", "review", "resolve", "summary", "compare"):
        r.add(f"task {name}", f"{cfg.model_for(name)}, reasoning {cfg.thinking_for(name)}, effort {cfg.effort_for(name)}, "
                         f"up to {cfg.max_output_tokens.get(name, 4000)} output tokens")
    r.add("api key", f"{cfg.api_key_env} is {'set' if cfg.api_key else 'not set'}")
    r.print()
    t = Report("Static prompt per task (cached by the provider)", ["Task", "Schema", "Chars", "About tokens"], right=("Chars", "About tokens"))
    for task, (_, schema_name) in TASKS.items():
        text = system_prompt(task, cfg.prompt_version)
        t.add(task, schema_name, len(text), len(text) // 4)
    t.print()
    return 0


def cmd_access_check(a: argparse.Namespace) -> int:
    from .access import markdown, run_all

    with log.group("Probe upstream channels"):
        probes = run_all()
        for p in probes:
            line = f"{p.area:<8} {p.channel:<28} {p.result:<9} {p.detail}"
            log.ok(line) if p.result in ("ok", "skipped") else log.warn(line, title=f"access: {p.channel}")
    r = Report("Access to upstream sources", ["Area", "Channel", "Method", "Result", "Detail", "Seconds"], right=("Seconds",))
    for p in probes:
        r.add(p.area, p.channel, p.method, p.result, p.detail, p.seconds)
    r.print()
    if a.out:
        Path(a.out).write_text(markdown(probes, a.where))
        console.print(f"wrote {a.out}")
    return 0


def cmd_access_report(a: argparse.Namespace) -> int:
    from .access import publish

    publish(Path(a.report).resolve(), a.push_url, a.log_url or None)
    return 0


def cmd_track(a: argparse.Namespace) -> int:
    from .ai.config import load_config
    from .layout import REPO_ROOT
    import json
    import traceback

    from .track import NoSource, save, summary, track

    try:
        res = track(a.family[0], a.target, dry_run=a.dry_run, limit=a.limit, check_build=not a.no_build)
    except NoSource as e:
        log.info(str(e))
        return 0
    except Exception as e:  # the status issue says the run crashed and links the log
        if a.json:
            Path(a.json).write_text(json.dumps({"family": a.family[0], "target": a.target,
                                                "crashed": log.redact(f"{type(e).__name__}: {e}")[:500],
                                                "where": log.redact(traceback.format_exc(limit=-3))[-1500:]}))
        raise
    if a.all:
        r = Report(f"{a.family[0]}/{a.target}: every commit", ["Commit", "Subject", "Result", "Why", "Patch"])
        for c in res.candidates:
            r.add(c.sha[:12], c.subject[:70], c.status, c.reason[:60], c.patch_file or "-")
        r.print()
    summary(res, load_config(), REPO_ROOT / ".cache" / "ai")
    if a.json:
        save(res, Path(a.json))
    return 0


def cmd_pr(a: argparse.Namespace) -> int:
    from .pr import open_or_update

    with log.group("Open or update the pull requests"):
        open_or_update(a.json, a.log_url or None, a.push_url)
    return 0


def cmd_changes(a: argparse.Namespace) -> int:
    import json
    import os

    from .changes import changed_files, plan

    p = plan(changed_files(a.base, a.head))
    r = Report("Jobs this change needs", ["Job", "Runs", "Why"])
    r.add("Tests and round trip", "yes" if p["tests"] else "no", "code, tests or patches changed" if p["tests"] else "nothing it covers changed")
    r.add("Lint published text", "yes" if p["lint"] else "no", "README or prompts changed" if p["lint"] else "no published text changed")
    r.add("Apply", str(len(p["apply"])), ", ".join(f"{t['family']}/{t['target']}" for t in p["apply"]) or "no patch changed")
    r.note(f"Changed files: {p['files']}")
    r.print()
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"apply={json.dumps(p['apply'])}\n")
            f.write(f"has_apply={'true' if p['apply'] else 'false'}\n")
            f.write(f"tests={'true' if p['tests'] else 'false'}\n")
            f.write(f"lint={'true' if p['lint'] else 'false'}\n")
    return 0


def cmd_paste(a: argparse.Namespace) -> int:
    import os

    try:
        url = log.paste(a.file)
    except OSError as e:
        log.warn(f"log upload failed: {e}", title="qlp paste")
        return 1
    console.print(f"[bold]Full log:[/] {url}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"\n**Full log{(' (' + a.title + ')') if a.title else ''}:** {url}\n")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"url={url}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="qlp", description="Keep the Qualcomm patch sets in sync with armbian/build.")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    def add(name: str, help_: str, fn, armbian: bool = True) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_, description=help_)
        sp.add_argument("--family", action="append", metavar="NAME", help="limit to one family (repeatable)")
        if armbian:
            sp.add_argument("--armbian", required=True, metavar="PATH", help="armbian/build git clone")
            sp.add_argument("--ref", default="upstream/main", help="armbian/build ref to read (default: %(default)s)")
        sp.set_defaults(fn=fn)
        return sp

    add("import", "Copy every family from armbian/build.", cmd_import)
    add("check", "Fail if the repo differs from armbian/build.", cmd_check)
    sp = add("reconcile", "Bring changes made directly in armbian/build into the repo, keeping ours.", cmd_reconcile)
    sp.add_argument("--write", action="store_true", help="write the result into the checkout")
    sp.add_argument("--push-url", help="open or update the bot/armbian-import pull request (CI only)")
    add("export", "Write the files back into an armbian/build checkout.", cmd_export, armbian=False).add_argument(
        "--dest", required=True, metavar="PATH", help="armbian/build checkout to write into")
    sp = add("apply-check", "Apply each series on its base like Armbian does.", cmd_apply_check, armbian=False)
    sp.add_argument("--target", action="append", metavar="BRANCH", help="limit to one Armbian branch (repeatable)")
    sp.add_argument("-v", "--verbose", action="store_true", help="list every patch with fuzz or errors")
    add("docs", "Refresh the board table in README.md and .github/CODEOWNERS.", cmd_docs, armbian=False)
    sp = sub.add_parser("lint-prose", help="Check text for em dashes, semicolons, emoji and chatbot wording.")
    sp.add_argument("files", nargs="+", metavar="FILE")
    sp.set_defaults(fn=cmd_lint_prose)
    sp = sub.add_parser("labels", help="Show the PR labels, or sync them to a repo.")
    sp.add_argument("--repo", metavar="OWNER/NAME", help="create or update the labels on this repo")
    sp.add_argument("--dry-run", action="store_true", help="list what would be synced")
    sp.set_defaults(fn=cmd_labels)
    sp = sub.add_parser("access-check", help="Probe the git, lore and API channels the tracker reads from.")
    sp.add_argument("--out", metavar="FILE", help="also write the result as markdown")
    sp.add_argument("--where", default="a local machine", help="where the probe ran, for the report")
    sp.set_defaults(fn=cmd_access_check)
    sp = sub.add_parser("access-report", help="Open or update the access report pull request when a result changed (CI).")
    sp.add_argument("--report", default="docs/access.md", help="report written by access-check --out")
    sp.add_argument("--push-url", required=True)
    sp.add_argument("--log-url", help="link to the full log for the pull request")
    sp.set_defaults(fn=cmd_access_report)
    sub.add_parser("ai", help="Show the AI settings and the size of each static prompt.").set_defaults(fn=cmd_ai)
    sp = sub.add_parser("ai-probe", help="Send one fixed assessment batch with several reasoning settings and compare the cost.")
    sp.add_argument("--tools", action="store_true", help="check a multi-turn call with the review tools instead")
    sp.add_argument("--mcp", action="store_true", help="check the web search and web reader MCP servers instead")
    sp.set_defaults(fn=cmd_ai_probe)

    sp = sub.add_parser("track", help="Find vendor commits our series is missing and backport them.")
    sp.add_argument("--family", action="append", required=True, metavar="NAME")
    sp.add_argument("--target", default="edge", metavar="BRANCH", help="Armbian branch (default: %(default)s)")
    sp.add_argument("--dry-run", action="store_true", help="do not write patch files")
    sp.add_argument("--limit", type=int, default=40, help="most patches per run (default: %(default)s)")
    sp.add_argument("--all", action="store_true", help="list every commit, not only the new ones")
    sp.add_argument("--no-build", action="store_true", help="skip the build check of the backports")
    sp.add_argument("--json", metavar="FILE", help="write the full result as JSON")
    sp.set_defaults(fn=cmd_track)
    sp = sub.add_parser("pr", help="Commit the patches of a track result and open or update one pull request per group.")
    sp.add_argument("--json", required=True, metavar="FILE", help="result written by qlp track --json")
    sp.add_argument("--log-url", metavar="URL", help="full log link for the PR body")
    sp.add_argument("--push-url", required=True, metavar="URL", help="authenticated remote to push the bot branch to")
    sp.set_defaults(fn=cmd_pr)
    sp = sub.add_parser("changes", help="Decide which Verify jobs a change needs.")
    sp.add_argument("--base", help="base commit (empty or zeros means check everything)")
    sp.add_argument("--head", default="HEAD")
    sp.set_defaults(fn=cmd_changes)
    sp = sub.add_parser("paste", help="Upload a log file to the paste server, colors kept and secrets redacted.")
    sp.add_argument("file", metavar="FILE")
    sp.add_argument("--title", help="label for the job summary link")
    sp.set_defaults(fn=cmd_paste)

    a = p.parse_args(argv)
    if a.cmd not in ("paste", "lint-prose"):
        log.header(" ".join(sys.argv[1:]) if argv is None else " ".join(argv))
    try:
        return a.fn(a)
    except Exception:
        console.print_exception(max_frames=8)
        log.error(f"qlp {a.cmd} crashed, see the traceback above", title=f"qlp {a.cmd}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
