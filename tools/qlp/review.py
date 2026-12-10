"""AI review of the backports that applied and built (task T7), kept in the memo by patch content.

Two passes: every patch at the review effort, then the verdicts in review_recheck one by one at
review_escalate. A second look that fails keeps the first verdict, and is asked again after a week. So is a
quick verdict after a reply cut at the limit: it stands for a week, then the full review is tried again.
The key is the changed lines without hunk numbers, so a patch that only moved in its file keeps its review.
"""

from __future__ import annotations

import hashlib
import re
import json
import subprocess
import threading
from pathlib import Path

from . import ailog, verify, log
from .ai import harness, memo, pool
from .ai.agent import Toolbox, web_tools
from .ai.config import AIConfig
from .ai.tasks import Task, prompt_hash

FALLBACK = "low"     # effort for patches whose reply ran out of tokens, low answered 5 commits in 388 tokens in the probe
MAX_DIFF_LINES = 1200
MAX_CALLEE_LINES = 800   # definitions of the functions the patch calls, taken from our tree
MAX_FUNC_LINES = 120
COMMON = {"if", "for", "while", "switch", "return", "sizeof", "defined", "likely", "unlikely", "WARN_ON", "BUG_ON",
          "kfree", "kzalloc", "kmalloc", "devm_kzalloc", "mutex_lock", "mutex_unlock", "spin_lock", "spin_unlock",
          "spin_lock_irqsave", "spin_unlock_irqrestore", "dev_err", "dev_warn", "dev_info", "dev_dbg", "pr_err",
          "pr_warn", "pr_info", "pr_debug", "memset", "memcpy", "min", "max", "ARRAY_SIZE", "container_of",
          "IS_ERR", "PTR_ERR", "ERR_PTR", "readl", "writel", "readl_relaxed", "writel_relaxed", "BIT", "GENMASK",
          "FIELD_GET", "FIELD_PREP", "EXPORT_SYMBOL", "EXPORT_SYMBOL_GPL", "DRM_DEBUG", "DRM_ERROR", "DPU_DEBUG"}
CALL = re.compile(r"\b([A-Za-z_]\w{3,})\s*\(")
STYLE = {"ok": "green", "concern": "yellow", "block": "bold red"}


def changed_lines(work: Path, local: str) -> str:
    """The patch with the whole changed functions when that fits, else 3 lines of context, else changed lines only."""
    for ctx in ("--function-context", "--unified=3", "--unified=0"):
        diff = subprocess.run(["git", "show", "--format=", ctx, local], cwd=work, capture_output=True, text=True).stdout
        keep = [l for l in diff.splitlines() if not l.startswith(("index ", "+++", "---", "new file", "deleted file", "similarity", "rename "))]
        if len(keep) <= MAX_DIFF_LINES:
            return "\n".join(keep)
    extra = len(keep) - MAX_DIFF_LINES
    return "\n".join(keep[:MAX_DIFF_LINES]) + f"\n... {extra} more lines"


def callees(work: Path, local: str, diff: str) -> str:
    """Bodies of the functions the patch calls but does not show, from our tree, near the touched files."""
    files = subprocess.run(["git", "show", "--format=", "--name-only", local], cwd=work, capture_output=True, text=True).stdout.split()
    scope = sorted({str(Path(f).parent.parent if Path(f).parent.name not in ("", ".") else Path(f).parent) for f in files if f.endswith((".c", ".h"))})
    names: list[str] = []
    for line in diff.splitlines():
        if line.startswith(("+", "-", " ")):
            names += [n for n in CALL.findall(line) if n not in COMMON and n not in names]
    names = [n for n in names if not re.search(rf"^[ +-]?[A-Za-z].*\b{n}\s*\([^;]*$", diff, re.M)][:60]
    if not scope or not names:
        return ""
    grep = subprocess.run(["git", "grep", "-n", "-E", rf"^[A-Za-z].*[ *]({'|'.join(names)})\(", "--", *scope, "include/",
                           ":(exclude,glob)include/linux/*.h", ":(exclude,glob)include/asm-generic/**"],
                          cwd=work, capture_output=True, text=True).stdout.splitlines()
    found: dict[str, list[tuple[str, int]]] = {}
    for hit in grep:
        path, num, text = hit.split(":", 2)
        if text.rstrip().endswith((";", ",")):
            continue
        name = next((n for n in names if re.search(rf"[ *]{n}\(", text)), None)
        if name:
            found.setdefault(name, []).append((path, int(num)))
    out, used = [], 0
    for name in names:
        hits = found.get(name, [])
        if len(hits) > 1:  # an inline stub in a header next to the real body: keep the .c one
            hits = [h for h in hits if h[0].endswith(".c")]
        if len(hits) != 1:
            continue
        path, num = hits[0]
        lines = (work / path).read_text(errors="replace").splitlines()[num - 1:]
        end = next((i for i, l in enumerate(lines[:MAX_FUNC_LINES]) if l.startswith("}")), None)
        if end is None or used + end + 2 > MAX_CALLEE_LINES:
            continue
        out.append(f"// {path}:{num}\n" + "\n".join(lines[:end + 1]))
        used += end + 2
    return "\n\n".join(out)


CALLEES = "\n\n=== called functions as they are in our tree, not changed by this patch ===\n"


def _key(cfg: AIConfig, effort: str, subject: str, diff: str, profile: str) -> str:
    """The changed lines without hunk numbers or the called functions, the curated profile and the prompts."""
    tools = "tools" if cfg.review_tools else ""
    return memo.key("T7", cfg.model_for("review"), cfg.thinking_for("review"), effort, cfg.prompt_version,
                    prompt_hash("T7", cfg.prompt_version), tools, memo.profile_key(profile), subject,
                    memo.stable_diff(diff.split(CALLEES)[0]))


def _cache(state: Path, cfg: AIConfig, effort: str, subject: str, diff: str, profile: str = "") -> Path:
    """Where verdicts were kept before the memo, read once and moved over."""
    tools = "tools" if cfg.review_tools else ""
    parts = (cfg.model_for("review"), cfg.thinking_for("review"), effort, cfg.prompt_version, prompt_hash("T7", cfg.prompt_version),
             tools, profile, subject, diff)
    key = hashlib.sha256("\0".join(parts).encode()).hexdigest()
    return state / "review" / f"{key}.json"


def _flagged(item: dict) -> bool:
    return item["verdict"] in ("concern", "block")


def _recheck(item: dict, cfg: AIConfig) -> bool:
    return cfg.review_escalate != "off" and item["verdict"] in cfg.review_recheck


TOOLS_ON = "You have a read-only shell on the runner and lookups on GitHub. Check before you judge, the tool descriptions say what is where."
TOOLS_OFF = "No lookup tools in this call. Judge from the diff and the called functions shown."


def _ask(n: str, key: str, batch: list, family: str, base: str, profile: str, built: dict[str, list[str]], cfg: AIConfig,
         state: Path, effort: str, max_tokens: int, on_cut: str = "", tools: Toolbox | None = None):
    """batch: (candidate, diff, cache path). Logs one line and returns the outcome."""
    patches = [{"sha": c.sha, "subject": c.subject, "hardware": (c.ai or {}).get("hardware", ""),
                "reason": c.reason, "built": built.get(c.sha, []), "diff": diff} for c, diff, _ in batch]
    task = Task("T7", prompt_version=cfg.prompt_version, id=f"review-{family}-{batch[0][0].sha[:12]}-{len(batch)}",
                meta={"shas": [c.sha for c, _, _ in batch], "effort": effort, "max_tokens": max_tokens,
                      "max_tools_per_turn": cfg.max_tools_per_turn},
                fields={"FAMILY": family, "BASE": base, "PROFILE": profile, "PATCHES_JSON": json.dumps(patches, indent=1),
                        "TOOLS": TOOLS_ON if tools else TOOLS_OFF})
    res = harness.run(task, cfg, state, tools=tools)
    note = ""
    if res.status == "ok" and res.data:
        counts = {v: sum(1 for i in res.data["items"] if i["verdict"] == v) for v in STYLE}
        note = "  ".join(f"[{STYLE[v]}]{k} {v}[/]" for v, k in counts.items() if k)
        if res.tool_log:
            note += f"  [dim]{ailog.plural(len(res.tool_log), 'lookup')}[/]"
    elif res.truncated and not res.data:
        note = on_cut
    ailog.call(key, n, len(batch), res, note)
    return res


def _tokens(cfg: AIConfig, name: str) -> int:
    return cfg.max_output_tokens.get(name) or AIConfig().max_output_tokens[name]


def _one(job: tuple, ctx: tuple, effort: str, key: str, max_tokens: int, fallback: str):
    """Review one patch. A reply cut at the limit is asked again at the fallback effort, which answers in a few hundred tokens."""
    name, entry = job
    family, base, profile, built, cfg, state, work, vrange, series, notes = ctx
    retry = bool(fallback) and effort != fallback
    tools = (Toolbox(work, vrange, web_tools(cfg), cfg.web_calls_per_run, series=series, notes=notes)
             if cfg.review_tools and cfg.api == "anthropic" else None)
    res = _ask(name, key, [entry], family, base, profile, built, cfg, state, effort, max_tokens,
               f"[magenta]again at {fallback}[/]" if retry else "[red]no answer[/]", tools=tools)
    level = effort
    if res.truncated and not res.data and retry:
        level = fallback
        res = _ask(f"{name}l", key, [entry], family, base, profile, built, cfg, state, fallback, _tokens(cfg, "review"), "[red]no answer[/]")
    if res.status == "deferred":
        return None
    if res.status != "ok" or not res.data or not res.data["items"]:
        return "cut" if res.truncated else "rejected"
    item = res.data["items"][0]
    if level != effort:
        item["effort"] = level  # a quick verdict after a runaway reply, shown as such
    return item


def _run(todo: list, out: dict, missed: set, ctx: tuple, effort: str, tag: str, key: str, max_tokens: int,
         fallback: str = "", escalated: bool = False) -> set[str]:
    """One patch per call, cfg.parallel at once. Returns the shas left out because the AI deferred (quota)."""
    cfg = ctx[4]
    ailog.call_header()
    rejected, enough = [0], threading.Event()

    def job(j):
        r = _one(j, ctx, effort, key, max_tokens, fallback)
        if r == "rejected":
            rejected[0] += 1
            if rejected[0] >= 3 and not enough.is_set():
                enough.set()
                log.error("three review calls were rejected, stopping the review to save quota", title="review")
        return r

    jobs = [(f"{tag}{i + 1}", entry) for i, entry in enumerate(todo)]
    results = pool.run_all(jobs, job, cfg.parallel, stop=enough)
    later = set()
    for (_, (c, _, k)), r in zip(jobs, results):
        if isinstance(r, dict):
            if escalated:
                r["escalated"] = True
            out[c.sha] = r
            # a quick verdict after a cut reply stands for a week, then the full review is tried again
            memo.Memo(ctx[5]).put("review", k, r, retry_days=ctx[4].retry_days if r.get("effort") else None)
        else:
            missed.add(c.sha)
            if r is None:
                later.add(c.sha)
    if later:
        log.warn(f"AI deferred, {len(later)} patches wait for the next run", title="review")
    return later


def _prompt_diff(work: Path, local: str, extra: str = "") -> str:
    """What the model sees of a patch: the changed functions, the bodies of the functions it calls, then extra."""
    diff = changed_lines(work, local)
    ctx_src = callees(work, local, diff)
    return (diff + CALLEES + ctx_src if ctx_src else diff) + extra


def review(applied: list, work: Path, family: str, base: str, profile: str, built: dict[str, list[str]], cfg: AIConfig,
           state: Path, vendor_range: str = "", extra: dict[str, str] | None = None, series: str = "",
           notes: str = "", release: str = "") -> tuple[dict[str, dict], str]:
    """applied: (candidate, local sha) pairs, extra: text after a diff by sha, notes: refs for the shell, release: the
    span of a bump. Returns sha -> review item and the summary."""
    extra = extra or {}
    first, second = cfg.effort_for("review"), cfg.review_escalate
    out: dict[str, dict] = {}
    todo, again = [], []
    book = memo.Memo(state)
    second_key: dict[str, str] = {}
    for c, local in applied:
        # the key needs only the added and removed lines: the whole functions and the called ones are read from
        # the tree only for a patch the model is asked about, which on a quiet night is none
        more = extra.get(c.sha, "")
        quick = subprocess.run(["git", "show", "--format=", "--unified=0", local], cwd=work, capture_output=True,
                               text=True).stdout + more
        k1, k2 = _key(cfg, first, c.subject, quick, profile), _key(cfg, second, c.subject, quick, profile)
        second_key[c.sha] = k2
        i2 = book.get("review", k2) if second != "off" else None
        i1 = None if i2 else book.get("review", k1)
        diff = None
        if not (i1 or i2):  # entries from before the memo were keyed by the full prompt diff
            diff = _prompt_diff(work, local, more)
            i1 = book.get("review", k1, [_cache(state, cfg, first, c.subject, diff, profile)])
            i2 = book.get("review", k2, [_cache(state, cfg, second, c.subject, diff, profile)]) if second != "off" else None
        if i2:
            out[c.sha] = i2
        elif i1:
            out[c.sha] = i1
            if _recheck(out[c.sha], cfg):
                again.append((c, diff or _prompt_diff(work, local, more), k2))
        else:
            todo.append((c, diff or _prompt_diff(work, local, more), k1))
    log.info(f"{len(out)} reviews from cache, {len(todo)} to ask")
    if (todo or again) and (cfg.mode != "ci" or not cfg.api_key):
        log.warn(f"AI review unavailable (mode {cfg.mode}), {len(todo)} patches not reviewed", title="review")
        return out, ""
    ctx = (family, base, profile, built, cfg, state, work, vendor_range, series, notes)
    missed: set[str] = set()
    if todo:
        ailog.heading("pass 1", f"{ailog.plural(len(todo), 'patch')}, effort {first}, one per call, {cfg.parallel} at once")
        _run(todo, out, missed, ctx, first, "r", "review:1", _tokens(cfg, "review"), fallback=FALLBACK)
        ailog.flush_raw("AI review pass 1")
        again += [(c, diff, second_key[c.sha]) for c, diff, _ in todo if c.sha in out and _recheck(out[c.sha], cfg)]
    if again:
        ailog.heading("pass 2", f"{ailog.plural(len(again), 'patch')} with {' or '.join(cfg.review_recheck)}, effort {second}, one per call, {cfg.parallel} at once")
        kept: set[str] = set()
        later = _run(again, out, kept, ctx, second, "m", "review:2", _tokens(cfg, "review_escalate"), escalated=True)
        ailog.flush_raw("AI review pass 2")
        for c, _, k2 in again:
            if c.sha in kept - later and c.sha in out:  # no answer at this effort: keep the first verdict, ask again in a week
                book.put("review", k2, {**out[c.sha], "second_look": "no answer"}, retry_days=cfg.retry_days)
        if kept - later:
            log.info(f"{len(kept - later)} second looks gave no answer, their first verdict stays")
    if cfg.verify:
        diffs = {c.sha: (c.subject, diff) for c, diff, _ in todo + again}
        flagged = {c.sha: diffs.get(c.sha) or (c.subject, _prompt_diff(work, local, extra.get(c.sha, "")))
                   for c, local in applied if out.get(c.sha, {}).get("verdict") in ("concern", "block")}
        verify.check(out, flagged, ctx, release)
    rows = []
    for c, _ in applied:
        item = out.get(c.sha)
        if not item:
            if c.sha in missed:
                rows.append(("[red]not reviewed[/]", c.sha, c.subject, "no usable reply"))
        elif _flagged(item):
            rows.append((f"[{STYLE[item['verdict']]}]{item['verdict']}[/]", c.sha, c.subject, "; ".join(item["notes"]) or "-"))
        elif item.get("effort"):
            rows.append((f"[green]ok[/] [dim]{item['effort']}[/]", c.sha, c.subject, f"quick look at {item['effort']}, the full one ran out of tokens"))
    good = sum(1 for c, _ in applied if out.get(c.sha, {}).get("verdict") == "ok" and not out[c.sha].get("effort"))
    if good:
        rows.append(("[green]ok[/]", "", f"[green]{ailog.plural(good, 'patch')}[/]", ""))
    ailog.verdicts("verdicts", rows)
    counts = {v: sum(1 for c, _ in applied if out.get(c.sha, {}).get("verdict") == v) for v in STYLE}
    summary = (f"{len(out)} of {len(applied)} backports reviewed: " + ", ".join(f"{k} {v}" for v, k in counts.items())
               + (f", {len(applied) - len(out)} not reviewed." if len(out) < len(applied) else ".")) if out else ""
    return out, summary
