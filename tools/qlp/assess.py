"""AI assessment (task T6): batched first pass, then an investigated pass for unclear commits and skips near our code."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Callable
from fnmatch import fnmatch
from pathlib import Path

from . import ailog, log
from .ai import harness, memo, pool
from .ai.config import AIConfig
from .ai.tasks import Task, clean_depends, prompt_hash
from .gitops import KERNEL_GIT

MAX_DIFF_LINES = 200
MAX_MESSAGE_LINES = 20
TRAILER = re.compile(r"^(Signed-off-by|Reviewed-by|Acked-by|Tested-by|Cc|Link|Reported-by|Co-developed-by|Suggested-by):", re.I)


def excerpt(sha: str) -> tuple[str, str]:
    """Trimmed message (no trailers) and changed lines only, so a batch stays small."""
    msg = subprocess.run(["git", "-C", str(KERNEL_GIT), "show", "-s", "--format=%b", sha], capture_output=True, text=True).stdout
    body = [l for l in msg.splitlines() if l.strip() and not TRAILER.match(l)][:MAX_MESSAGE_LINES]
    diff = subprocess.run(["git", "-C", str(KERNEL_GIT), "show", "--format=", "--unified=0", sha], capture_output=True, text=True).stdout
    keep = [l for l in diff.splitlines() if l.startswith(("@@", "+", "-")) and not l.startswith(("+++", "---"))]
    cut = len(keep) > MAX_DIFF_LINES
    return "\n".join(body), "\n".join(keep[:MAX_DIFF_LINES]) + (f"\n... {len(keep) - MAX_DIFF_LINES} more lines" if cut else "")


def _inputs_hash(cfg: AIConfig, profile: str) -> str:
    """Prompts, schema and board profile: an answer is reused only when the model saw the same instructions."""
    return hashlib.sha256(f"{prompt_hash('T6', cfg.prompt_version)}\0{profile}".encode()).hexdigest()[:12]


def _folder(cfg: AIConfig, profile: str, model: str = "") -> str:
    return f"{model or cfg.model_for('triage')}-{cfg.thinking_for('triage')}-{cfg.effort_for('triage')}-{cfg.prompt_version}-{_inputs_hash(cfg, profile)}"


def _cache_path(state: Path, cfg: AIConfig, sha: str, profile: str = "") -> Path:
    """Where answers were kept before the memo, read once and moved over."""
    return state / "assess" / _folder(cfg, profile) / f"{sha}.json"


def _key(cfg: AIConfig, sha: str, profile: str) -> str:
    """The commit, the curated profile and the prompts. Any model with the same reasoning settings may answer."""
    return memo.key("T6", cfg.thinking_for("triage"), cfg.effort_for("triage"), cfg.prompt_version,
                    prompt_hash("T6", cfg.prompt_version), memo.profile_key(profile), sha)


def _save(state: Path, cfg: AIConfig, sha: str, profile: str, item: dict) -> None:
    memo.Memo(state).put("assess", _key(cfg, sha, profile), item)


def _ask(n: str, key: str, batch: list, commits: list, family: str, base: str, profile: str, cfg: AIConfig, state: Path,
         effort: str | None = None, tools=None):
    """One batch. Returns the items, "split" when the reply was cut at the output limit, or None to stop the run."""
    task = Task("T6", prompt_version=cfg.prompt_version, id=f"assess-{family}-{batch[0].sha[:12]}-{len(batch)}",
                meta={"shas": [c.sha for c in batch], "effort": effort, "max_tokens": cfg.max_output_tokens.get("triage_escalate", 16000) * len(batch) if effort else None},
                fields={"FAMILY": family, "BASE": base, "PROFILE": profile, "COMMITS_JSON": json.dumps(commits, indent=1)})
    res = harness.run(task, cfg, state, tools=tools)
    items = res.data["items"] if res.status == "ok" and res.data else []
    note = ""
    if items:
        counts = {d: sum(1 for i in items if i["decision"] == d) for d in ("take", "skip", "maybe")}
        note = "  ".join(f"[{STYLE[d]}]{v} {d}[/]" for d, v in counts.items() if v)
        if len(items) < len(batch):
            note += f"  [yellow]{len(batch) - len(items)} unanswered[/]"
    elif res.truncated and not res.data:
        note = f"[magenta]split {len(batch) // 2} + {len(batch) - len(batch) // 2}[/]" if len(batch) > 1 else "[red]no answer, first verdict stays[/]"
    ailog.call(key, n, len(batch), res, note)
    if res.status == "deferred":
        log.warn(f"AI deferred: {res.errors[0] if res.errors else 'quota'}, the rest waits for the next run", title="assessment")
        return None
    if res.truncated and not res.data:
        return "split"
    if not items:
        return []
    return items


STYLE = {"take": "green", "skip": "dim", "maybe": "yellow"}


def _run_batches(todo: list, out: dict, family: str, base: str, profile: str, cfg: AIConfig, state: Path,
                 effort: str | None, size: int, tag: str, key: str) -> None:
    # Batches are filled up to 70% of the prompt limit or `size` commits, whichever comes first.
    budget = int(cfg.max_prompt_kb * 1024 * 0.7)
    batches: list[tuple[list, list]] = []
    cur, cur_json, used = [], [], 0
    for c in todo:
        message, diff = excerpt(c.sha)
        item = {"sha": c.sha, "subject": c.subject, "author": c.author, "message": message,
                "files": c.paths[:30], "evidence": c.reason, "diff": diff}
        n = len(json.dumps(item))
        if cur and (len(cur) >= size or used + n > budget):
            batches.append((cur, cur_json))
            cur, cur_json, used = [], [], 0
        cur.append(c)
        cur_json.append(item)
        used += n
    if cur:
        batches.append((cur, cur_json))
    ailog.call_header()
    queue = [(f"{tag}{i + 1}", b, c) for i, (b, c) in enumerate(batches)]
    failures = 0
    while queue:
        n, batch, commits = queue.pop(0)
        res = _ask(n, key, batch, commits, family, base, profile, cfg, state, effort)
        if res is None:
            break
        failures = failures + 1 if res == [] else 0
        if failures >= 2:
            log.error("two batches in a row were rejected, stopping the assessment to save quota", title="assessment")
            break
        if res == "split":
            if len(batch) > 1:
                half = len(batch) // 2
                queue[:0] = [(f"{n}a", batch[:half], commits[:half]), (f"{n}b", batch[half:], commits[half:])]
            continue
        answered = {item["sha"] for item in res}
        missing = [i for i, c in enumerate(batch) if c.sha not in answered]
        if missing and res and not n.endswith("r"):
            queue.append((f"{n}r", [batch[i] for i in missing], [commits[i] for i in missing]))
        for item in res:
            if effort:
                item["escalated"] = True
            out[item["sha"]] = item
            _save(state, cfg, item["sha"], profile, item)


def _run_each(todo: list, out: dict, family: str, base: str, profile: str, cfg: AIConfig, state: Path, effort: str, tag: str,
              key: str, tools: Callable | None = None) -> None:
    """One commit per call with a fresh toolbox, unanswered commits keep their first verdict."""
    ailog.call_header()

    def job(j):
        n, c = j
        message, diff = excerpt(c.sha)
        item = {"sha": c.sha, "subject": c.subject, "author": c.author, "message": message,
                "files": c.paths[:30], "evidence": c.reason, "diff": diff}
        r = _ask(n, key, [c], [item], family, base, profile, cfg, state, effort, tools() if tools else None)
        if r is None:
            return None
        return r[0] if isinstance(r, list) and r else "failed"

    jobs = [(f"{tag}{i + 1}", c) for i, c in enumerate(todo)]
    for (_, c), r in zip(jobs, pool.run_all(jobs, job, cfg.parallel)):
        if r is None:
            continue  # deferred, asked again next run
        answer = {**r, "escalated": True} if isinstance(r, dict) else {**out[c.sha], "escalated": True, "second_look": "no answer"}
        out[c.sha] = answer
        _save(state, cfg, c.sha, profile, answer)


def _unclear(a: dict) -> bool:
    return a["decision"] == "maybe" or a["confidence"] == "low"


def _follows(path: str, patterns: list[str]) -> bool:
    return any(path.startswith(p) if p.endswith("/") else fnmatch(path, p) for p in patterns)


def relevant(c, patterns: list[str], taken_files: set[str]) -> bool:
    """Touches built code, our DT, a followed path, a patch we carry or a file of a commit we take."""
    ev = getattr(c, "evidence", "") or c.reason or ""
    parts = [p.strip() for p in ev.split(";")]
    return (any(p.startswith(("built:", "builds ", "our DT:", "touches ", "fixes")) for p in parts) or
            any(_follows(p, patterns) for p in c.paths) or bool(set(c.paths) & taken_files))


def _counts(answers: list[dict], unclear: bool = False) -> str:
    take = sum(1 for a in answers if a["decision"] == "take" and not (unclear and _unclear(a)))
    skip = sum(1 for a in answers if a["decision"] == "skip" and not (unclear and _unclear(a)))
    rest = len(answers) - take - skip
    return f"[green]{take} take[/]  [dim]{skip} skip[/]  [yellow]{rest} {'unclear' if unclear else 'maybe'}[/]"


def assess(cands: list, family: str, base: str, profile: str, cfg: AIConfig, state: Path, tools: Callable | None = None,
           paths: list[str] | None = None) -> dict[str, dict]:
    """sha -> assessment, unanswered commits missing. tools makes a Toolbox, paths are the followed globs."""
    out: dict[str, dict] = {}
    todo = []
    book = memo.Memo(state)
    for c in cands:
        legacy = [_cache_path(state, cfg, c.sha, profile)] + sorted((state / "assess").glob(f"{_folder(cfg, profile, '*')}/{c.sha}.json"))
        hit = book.get("assess", _key(cfg, c.sha, profile), legacy)
        if hit:
            out[c.sha] = hit
            out[c.sha]["depends_on"] = clean_depends(out[c.sha].get("depends_on") or [])
        else:
            todo.append(c)
    log.info(f"{len(out)} assessments from cache, {len(todo)} to ask")
    if cfg.mode != "ci" or not cfg.api_key:
        if todo:
            log.warn(f"AI assessment unavailable (mode {cfg.mode}, key {'set' if cfg.api_key else 'missing'}), "
                     f"{len(todo)} commits wait", title="assessment")
        return out
    passes = []
    if todo:
        ailog.heading("pass 1", f"{ailog.plural(len(todo), 'commit')}, effort {cfg.effort_for('triage')}, up to {cfg.triage_batch} per call")
        _run_batches(todo, out, family, base, profile, cfg, state, effort=None, size=cfg.triage_batch, tag="a", key="assessment:1")
        ailog.flush_raw("AI assessment pass 1")
        first = [out[c.sha] for c in todo if c.sha in out]
        passes.append(["1 all new", cfg.effort_for("triage"), str(cfg.triage_batch), "assessment:1", _counts(first, unclear=True)])
    taken = {p for c in cands if out.get(c.sha, {}).get("decision") == "take" for p in c.paths}
    hard = [c for c in cands if c.sha in out and not out[c.sha].get("escalated") and
            (_unclear(out[c.sha]) or (cfg.verify and out[c.sha]["decision"] == "skip" and relevant(c, paths or [], taken)))]
    if hard and cfg.triage_escalate != "off":
        ailog.heading("pass 2", f"{ailog.plural(len(hard), 'commit')} unclear or skipped near our code, investigated "
                      f"one per call at effort {cfg.triage_escalate}, {cfg.parallel} at once")
        _run_each(hard, out, family, base, profile, cfg, state, cfg.triage_escalate, "h", "assessment:2", tools)
        ailog.flush_raw("AI assessment pass 2")
        passes.append(["2 unclear only", cfg.triage_escalate, "1", "assessment:2", _counts([out[c.sha] for c in hard])])
    if passes:
        rows = []
        for label, effort, size, key, result in passes:
            s = ailog.STATS.get(key, ailog.Stats())
            rows.append([label, effort, size, str(s.calls), ailog.tokens(s.output), ailog.duration(s.seconds), result])
        ailog.table([("pass", {}), ("effort", {}), ("batch", {"justify": "right"}), ("calls", {"justify": "right"}),
                     ("tokens out", {"justify": "right"}), ("time", {"justify": "right"}), ("result", {})], rows, rounded=True)
    maybe = [(c, out[c.sha]) for c in cands if c.sha in out and out[c.sha]["decision"] == "maybe"]
    ailog.verdicts(f"still maybe, your call ({len(maybe)})", [("[yellow]maybe[/]", c.sha, c.subject, a["reason"]) for c, a in maybe])
    skipped = [(c, out[c.sha]) for c in cands if c.sha in out and out[c.sha]["decision"] == "skip"]
    with log.group(f"Skipped by the AI ({len(skipped)})"):
        ailog.verdicts(f"skipped ({len(skipped)})", [("[dim]skip[/]" + (" [green]checked[/]" if a.get("escalated") and not a.get("second_look") else
                                                                    " [yellow]second look failed[/]" if a.get("second_look") else ""),
                                                      c.sha, c.subject, a["reason"]) for c, a in skipped])
    return out
