"""Multi-turn calls with read-only tools on our kernel tree, so the model checks code instead of guessing it.

Anthropic Messages API only. Every turn is one provider call and counts against the budget.
Tool output is file content from vendor trees: it goes back wrapped in the prompt's nonce data blocks, never as instructions.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from .. import log
from . import mcp
from .config import AIConfig
from .providers import Deferred, ProviderError, Reply, _post, _usage, run_deadline

MAX_TOOL_LINES = 120
MAX_GREP_HITS = 30
MAX_HISTORY_CHARS = 2500
MAX_VENDOR_HITS = 20
MAX_MAINLINE_HITS = 8
GITHUB_DOWN = "GitHub lookup unavailable (rate limited), do not retry it in this call"
TOOLS = [
    {"name": "grep", "description": "Search our kernel tree (the whole batch applied) with a POSIX extended regex. "
                                    "Returns file:line:text, at most 30 hits.",
     "input_schema": {"type": "object", "properties": {
         "pattern": {"type": "string", "description": "extended regex, for example 'dw_pcie_suspend_noirq\\('"},
         "path": {"type": "string", "description": "file or directory to search in, for example drivers/pci/controller/dwc"}},
         "required": ["pattern"]}},
    {"name": "read", "description": "Read lines of a file in our kernel tree, at most 120 lines per call.",
     "input_schema": {"type": "object", "properties": {
         "path": {"type": "string"}, "start": {"type": "integer", "description": "first line, from 1"},
         "lines": {"type": "integer", "description": "how many lines, at most 120"}}, "required": ["path"]}},
    {"name": "definition", "description": "Body of a C function, macro or struct in our kernel tree, found by name.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"}, "path": {"type": "string", "description": "optional directory to narrow the search"}},
         "required": ["name"]}},
    {"name": "our_patch", "description": "Which of our patch files added the given lines of a file in our tree. "
                                         "Answers with the patch file name for each line range.",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "start": {"type": "integer"},
                                                       "lines": {"type": "integer", "description": "how many lines, at most 80"}},
                      "required": ["path", "start"]}},
    {"name": "armbian_history", "description": "Commits and pull requests in armbian/build that added or changed one of "
                                               "our patch files, with their messages and PR descriptions: why the patch exists.",
     "input_schema": {"type": "object", "properties": {"patch": {"type": "string", "description": "patch file name"}},
                      "required": ["patch"]}},
    {"name": "vendor_commits", "description": "Search the messages of the vendor branch commits we track (taken or not), "
                                              "for example a follow-up with 'Fixes: <sha>' or a companion patch.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string", "description": "extended regex on the message"}},
                      "required": ["pattern"]}},
    {"name": "mainline_commits", "description": "Search mainline Linux (torvalds/linux) commits by text, for example a function "
                                                "name, a subject or 'Fixes: <sha12>'. Returns up to 8 commits, newest first.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "mainline_commit", "description": "Message and changed lines of one mainline commit by sha.",
     "input_schema": {"type": "object", "properties": {"sha": {"type": "string"}}, "required": ["sha"]}},
]


class GitHubUnavailable(Exception):
    """GitHub refused with 403 or 429: rate limited, the model should stop asking."""


_GH_STATE = {"warned": False}


def _github(path: str, params: dict | None = None) -> dict:
    url = f"https://api.github.com/{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    headers = {"accept": "application/vnd.github+json", "user-agent": "qlp"}
    if os.environ.get("GH_TOKEN"):
        headers["authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
    for _ in range(2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                raise GitHubUnavailable(f"HTTP {e.code}") from None
            if e.code != 401 or "authorization" not in headers:
                raise
            headers.pop("authorization")  # the app token lasts one hour, a long run goes on without it
            if not _GH_STATE["warned"]:
                _GH_STATE["warned"] = True
                log.warn("GitHub token refused (401), lookups go on unauthenticated with a lower rate limit", title="ai")
    raise GitHubUnavailable("no answer")


def data_block(nonce: str, name: str, text: str) -> str:
    """Tool output as a data block with the prompt's nonce, so the model treats it as data."""
    text = text.replace(f"data-{nonce}", "data-redacted")
    return f'<data-{nonce} name="tool:{name}">\n{text}\n</data-{nonce}>'


BLOCKED_HOSTS = ("kernel.org",)  # lore and git.kernel.org sit behind Anubis, we do not fetch around it
_WEB: dict[str, tuple[mcp.Server, dict]] = {}  # our tool name -> (server, MCP tool spec), filled once per run
_WEB_LOCK = threading.Lock()
_WEB_STATE = {"ready": False, "used": 0, "tried": 0}  # used: successful calls, tried: every attempt


def web_tools(cfg: AIConfig) -> dict[str, tuple[mcp.Server, dict]]:
    """Connect once to the configured MCP servers. A server that fails is left out, the review goes on without it."""
    with _WEB_LOCK:
        if _WEB_STATE["ready"] or not cfg.web_tools or not cfg.api_key:
            return _WEB
        _WEB_STATE["ready"] = True
        for ours, (url, remote) in {"web_search": (cfg.mcp_web_search, "webSearchPrime"),
                                    "web_read": (cfg.mcp_web_reader, "webReader")}.items():
            if not url:
                continue
            try:
                server = mcp.Server(url, cfg.api_key)
                tools = server.connect()
                spec = tools.get(remote) or next(iter(tools.values()), None)
                if spec:
                    _WEB[ours] = (server, spec)
            except mcp.MCPError:
                pass
        return _WEB


class Toolbox:
    """Read-only access to one git work tree, plus the web tools when the config turns them on."""

    def __init__(self, work: Path, vendor_range: str = "", web: dict | None = None, web_limit: int = 0,
                 series: str = "", armbian_dir: str = ""):
        self.work = work.resolve()
        self.series = series            # commit with our whole series, one commit per patch below it
        self.armbian_dir = armbian_dir  # patch folder in armbian/build, for example patch/kernel/archive/sm8750-7.3
        self.vendor_range = vendor_range  # base..tip of the vendor branch, empty when unknown
        self.web = web or {}
        self.web_limit = web_limit       # web calls allowed for the whole run, shared by every toolbox
        self.log: list[str] = []

    def specs(self) -> list[dict]:
        extra = []
        for ours, (_, spec) in self.web.items():
            hint = (" Pages on kernel.org (lore, git.kernel.org) cannot be read, use mainline_commits instead."
                    if ours == "web_read" else " Use it for what our tree and mainline cannot answer, such as a mailing list "
                    "discussion, a newer revision of a series, a datasheet or another distribution's patch.")
            extra.append({"name": ours, "description": (spec.get("description") or ours)[:400] + hint,
                          "input_schema": spec.get("inputSchema") or {"type": "object", "properties": {}}})
        missing = {"our_patch": not self.series, "armbian_history": not self.armbian_dir, "vendor_commits": not self.vendor_range}
        return [t for t in TOOLS if not missing.get(t["name"])] + extra

    def _web_call(self, ours: str, args: dict) -> str:
        server, spec = self.web[ours]
        text = json.dumps(args).lower()
        if ours == "web_read" and any(h in text for h in BLOCKED_HOSTS):
            return "kernel.org pages are not read by this tool, use mainline_commits or mainline_commit"
        with _WEB_LOCK:
            if _WEB_STATE["used"] >= self.web_limit or _WEB_STATE["tried"] >= 2 * self.web_limit:
                return "no web calls left in this run"
            _WEB_STATE["tried"] += 1
        try:
            out = server.call(spec["name"], args)
        except Exception as e:  # any failure goes back to the model as text, the run goes on
            return f"web tool failed: {type(e).__name__}: {str(e)[:200]}"
        if not out.startswith("tool error: "):
            with _WEB_LOCK:
                _WEB_STATE["used"] += 1
        return out[:6000] + ("\n... cut" if len(out) > 6000 else "")

    def _path(self, rel: str) -> Path | None:
        rel = (rel or "").strip().lstrip("/")
        if not rel:
            return self.work
        p = (self.work / rel).resolve()
        if p != self.work and self.work not in p.parents or ".git" in p.relative_to(self.work).parts:
            return None
        return p if p.exists() else None

    def run(self, name: str, args: dict) -> str:
        """Run one tool. Never raises: any failure is returned to the model as text."""
        if not isinstance(args, dict):
            args = {}
        if name in self.web:
            out = self._web_call(name, args)
            self.log.append(f"{name} {' '.join(str(v) for v in args.values())}"[:120])
            return out
        try:
            out = getattr(self, f"_{name}")(**{k: v for k, v in args.items() if k in ("pattern", "path", "start", "lines", "name", "query", "sha", "patch")})
        except (TypeError, AttributeError):
            out = f"unknown tool or bad arguments: {name} {args}"
        except GitHubUnavailable:
            out = GITHUB_DOWN
        except Exception as e:
            out = f"error: {type(e).__name__}: {str(e)[:200]}"
        self.log.append(f"{name} {' '.join(str(v) for v in args.values())}"[:120])
        return out

    def _grep(self, pattern: str, path: str = "") -> str:
        where = self._path(path)
        if where is None:
            return f"no such path in our tree: {path}"
        r = subprocess.run(["git", "grep", "-n", "-I", "-E", "-e", pattern, "--", str(where.relative_to(self.work)) if where != self.work else "."],
                           cwd=self.work, capture_output=True, text=True, timeout=60)
        hits = r.stdout.splitlines()
        if r.returncode > 1:
            return f"grep failed: {r.stderr.strip()[:200]}"
        if not hits:
            return "no match"
        more = f"\n... {len(hits) - MAX_GREP_HITS} more hits, narrow the path or the pattern" if len(hits) > MAX_GREP_HITS else ""
        return "\n".join(h[:240] for h in hits[:MAX_GREP_HITS]) + more

    def _read(self, path: str, start: int = 1, lines: int = MAX_TOOL_LINES) -> str:
        p = self._path(path)
        if p is None or not p.is_file():
            return f"no such file in our tree: {path}"
        text = p.read_text(errors="replace").splitlines()
        start = max(1, int(start))
        chunk = text[start - 1:start - 1 + min(int(lines), MAX_TOOL_LINES)]
        return "\n".join(f"{start + i}: {l}" for i, l in enumerate(chunk)) + (f"\n(file has {len(text)} lines)" if chunk else "(past the end)")

    def _definition(self, name: str, path: str = "") -> str:
        if not re.fullmatch(r"\w+", name or ""):
            return "name must be a C identifier"
        where = self._path(path) or self.work
        rel = str(where.relative_to(self.work)) if where != self.work else "."
        pat = rf"^([A-Za-z].*[ *]{name}\(|#define {name}\b|struct {name} \{{)"
        r = subprocess.run(["git", "grep", "-n", "-E", pat, "--", rel], cwd=self.work, capture_output=True, text=True, timeout=60)
        hits = [h for h in r.stdout.splitlines() if not h.rstrip().endswith((";", ","))]
        if not hits:
            return f"no definition of {name} found under {rel}"
        out = []
        for hit in sorted(hits, key=lambda h: not h.split(":")[0].endswith(".c"))[:3]:
            file, num = hit.split(":")[:2]
            body = (self.work / file).read_text(errors="replace").splitlines()[int(num) - 1:]
            end = next((i for i, l in enumerate(body[:MAX_TOOL_LINES]) if l.startswith(("}", "};")) or
                        (l.startswith("#define") and not l.rstrip().endswith("\\"))), min(len(body), 40) - 1)
            out.append(f"// {file}:{num}\n" + "\n".join(body[:end + 1]))
        return "\n\n".join(out) + (f"\n\n({len(hits)} definitions, showing 3)" if len(hits) > 3 else "")


    def _our_patch(self, path: str, start: int, lines: int = 20) -> str:
        if not self.series:
            return "our series is not available in this call"
        p = self._path(path)
        if p is None:
            return f"no such file in our tree: {path}"
        start, end = max(1, int(start)), max(1, int(start)) + min(int(lines), 80) - 1
        r = subprocess.run(["git", "blame", "--porcelain", "-L", f"{start},{end}", self.series, "--",
                            str(p.relative_to(self.work))], cwd=self.work, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            return f"blame failed: {r.stderr.strip()[:200]}"
        subjects, rows, line = {}, [], start
        for l in r.stdout.splitlines():
            parts = l.split()
            if len(parts) >= 3 and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
                current = parts[0]
            elif l.startswith("summary "):
                subjects[current] = l[8:]
            elif l.startswith("\t"):
                s = subjects.get(current, "")
                rows.append((line, s.removeprefix("patch: ") if s.startswith("patch: ") else "upstream kernel (not one of our patches)"))
                line += 1
        out, prev = [], None
        for n, who in rows:
            if who != prev:
                out.append(f"from line {n}: {who}")
                prev = who
        return "\n".join(out) or "no lines"

    def _armbian_history(self, patch: str) -> str:
        if not self.armbian_dir or not re.fullmatch(r"[\w.+-]+", patch or ""):
            return "unknown patch folder or bad file name"
        parent, folder = self.armbian_dir.rsplit("/", 1)
        family = folder.rsplit("-", 1)[0]  # sm8750-7.3 -> sm8750, older kernels used sm8750-7.2 and so on
        try:
            folders = sorted((d["name"] for d in _github(f"repos/armbian/build/contents/{parent}")
                              if d["type"] == "dir" and d["name"].startswith(f"{family}-")), reverse=True)
        except OSError:
            folders = [folder]
        commits = []
        for f in folders[:4]:
            commits += _github("repos/armbian/build/commits", {"path": f"{parent}/{f}/{patch}", "per_page": 4})
        if not commits:
            return f"no armbian/build commit touches {patch} in {', '.join(folders[:4])} (it may have been renamed)"
        out, seen = [], set()
        for c in commits[:8]:
            msg = c["commit"]["message"].strip()
            out.append(f"commit {c['sha'][:12]} {c['commit']['author']['date'][:10]} {c['commit']['author']['name']}\n"
                       + "\n".join(msg.splitlines()[:8]))
            for pr in _github(f"repos/armbian/build/commits/{c['sha']}/pulls"):
                if pr["number"] in seen:
                    continue
                seen.add(pr["number"])
                body = re.sub(r"<!--.*?-->", "", pr.get("body") or "", flags=re.S)
                body = re.split(r"\n#+ *Summary by CodeRabbit", body)[0].strip()  # bot summaries add nothing
                out.append(f"PR #{pr['number']} {pr['title']}\n{body[:700]}")
        text = "\n\n".join(out)
        return text[:MAX_HISTORY_CHARS] + ("\n... cut" if len(text) > MAX_HISTORY_CHARS else "")

    def _vendor_commits(self, pattern: str) -> str:
        if not self.vendor_range:
            return "vendor branch not available in this run"
        r = subprocess.run(["git", "log", "--format=%h %s", "-E", "-i", f"--grep={pattern}", self.vendor_range],
                           cwd=self.work, capture_output=True, text=True, timeout=60)
        hits = r.stdout.splitlines()
        more = f"\n... {len(hits) - MAX_VENDOR_HITS} more, narrow the pattern" if len(hits) > MAX_VENDOR_HITS else ""
        return "\n".join(h[:160] for h in hits[:MAX_VENDOR_HITS]) + more if hits else "no match"

    def _mainline_commits(self, query: str) -> str:
        data = _github("search/commits", {"q": f"repo:torvalds/linux {query}", "per_page": MAX_MAINLINE_HITS,
                                         "sort": "committer-date"})
        items = data.get("items", [])
        if not items:
            return "no match in mainline"
        return "\n".join(f"{i['sha'][:12]} {i['commit']['committer']['date'][:10]} {i['commit']['message'].splitlines()[0]}"
                         for i in items[:MAX_MAINLINE_HITS]) + f"\n({data.get('total_count', len(items))} matches)"

    def _mainline_commit(self, sha: str) -> str:
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha or ""):
            return "sha must be hex"
        c = _github(f"repos/torvalds/linux/commits/{sha}")
        lines = [c["commit"]["message"].strip(), ""]
        for f in c.get("files", []):
            lines.append(f"--- {f['filename']}")
            lines += [l for l in (f.get("patch") or "").splitlines() if l.startswith(("@@", "+", "-"))]
        extra = len(lines) - MAX_TOOL_LINES
        return "\n".join(lines[:MAX_TOOL_LINES]) + (f"\n... {extra} more lines" if extra > 0 else "")


_TOOL_CHOICE = {"ok": True}  # cleared when the endpoint refuses tool_choice none


def complete(cfg: AIConfig, system: str, prompt: str, *, tools: Toolbox, max_turns: int, allow: Callable[[int], str | None],
             max_tokens: int = 16000, model: str | None = None, thinking: str | None = None, effort: str | None = None,
             nonce: str = "", meter: dict | None = None, history: list | None = None, max_tools_per_turn: int = 0) -> Reply:
    """Loop until the model answers without asking for a tool. The last turn sends tool_choice none to get the answer.

    allow(n) is asked before every call with the n calls this loop already made. meter, when given, is updated after
    every call with "calls" and "usage", so the caller can record turns even when the loop raises. history replaces
    the prompt with a whole conversation, for one more turn after a reply that did not parse."""
    if cfg.api != "anthropic":
        raise ProviderError("tools need the anthropic api")
    if not cfg.api_key:
        raise ProviderError(f"{cfg.api_key_env} is not set")
    model = model or cfg.model
    nonce = nonce or secrets.token_hex(6)
    meter = meter if meter is not None else {}
    start = time.monotonic()
    auth = {"x-api-key": cfg.api_key} if cfg.auth == "x-api-key" else {"authorization": f"Bearer {cfg.api_key}"}
    headers = {**auth, "anthropic-version": "2023-06-01", **cfg.extra_headers}
    messages: list[dict] = list(history) if history else [{"role": "user", "content": prompt}]
    usage = meter.setdefault("usage", {"input": 0, "output": 0, "cached": 0})
    reasoning, turns, data = [], 0, {}
    while True:
        stop = allow(turns)
        if stop:
            raise Deferred(stop)
        final = turns >= max_turns
        body = {"model": model, "max_tokens": max_tokens, "system": [{"type": "text", "text": system}],
                "messages": messages, "tools": tools.specs()}
        if final and _TOOL_CHOICE["ok"]:
            body["tool_choice"] = {"type": "none"}
        if effort and effort != "default":
            body["output_config"] = {"effort": effort}
        if thinking == "disabled":
            body["thinking"] = {"type": "disabled"}
        url = f"{cfg.base_url.rstrip('/')}/v1/messages"
        try:
            data = _post(url, headers, body, cfg.timeout_s, deadline=run_deadline(cfg))
        except ProviderError as e:
            if "tool_choice" not in body or isinstance(e, Deferred) or "tool_choice" not in str(e):
                raise
            _TOOL_CHOICE["ok"] = False  # endpoint without tool_choice none, the closing text alone asks for the answer
            body.pop("tool_choice")
            data = _post(url, headers, body, cfg.timeout_s, deadline=run_deadline(cfg))
        turns += 1
        meter["calls"] = meter.get("calls", 0) + 1
        for k, v in _usage("anthropic", data.get("usage") or {}).items():
            usage[k] = usage.get(k, 0) + v
        content = data.get("content") or []
        reasoning += [b.get("thinking", "") for b in content if b.get("type") == "thinking"]
        calls = [b for b in content if b.get("type") == "tool_use"]
        if data.get("stop_reason") != "tool_use" or not calls or final:
            break
        messages.append({"role": "assistant", "content": content})
        results = []
        for i, b in enumerate(calls):
            if max_tools_per_turn and i >= max_tools_per_turn:
                out = f"limit reached: at most {max_tools_per_turn} lookups per turn, this one was not run"
            else:
                out = tools.run(b.get("name", ""), b.get("input") or {})
            results.append({"type": "tool_result", "tool_use_id": b["id"], "content": data_block(nonce, b.get("name", ""), out)})
        if turns >= max_turns:
            results.append({"type": "text", "text": "No more tool calls are available. Reply now with the JSON object only."})
        messages.append({"role": "user", "content": results})
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    convo = messages + [{"role": "assistant", "content": [{"type": "text", "text": text or "(no answer)"}]}]
    return Reply(text=text, model=data.get("model", model), usage=dict(usage), duration_s=round(time.monotonic() - start, 1),
                 truncated=data.get("stop_reason") == "max_tokens", reasoning="\n".join(reasoning), calls=turns,
                 tool_log=list(tools.log), messages=convo)
