"""Multi-turn calls with read-only tools on our kernel tree, so the model checks code instead of guessing it.

Anthropic Messages API only. Every turn is one provider call and counts against the budget.
Tool output is file content from vendor trees: it goes back as data, never as instructions.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from . import mcp
from .config import AIConfig
from .providers import Deferred, ProviderError, Reply, _post, _usage

MAX_TOOL_LINES = 150
MAX_GREP_HITS = 60
TOOLS = [
    {"name": "grep", "description": "Search our kernel tree (the whole batch applied) with a POSIX extended regex. "
                                    "Returns file:line:text, at most 60 hits.",
     "input_schema": {"type": "object", "properties": {
         "pattern": {"type": "string", "description": "extended regex, for example 'dw_pcie_suspend_noirq\\('"},
         "path": {"type": "string", "description": "file or directory to search in, for example drivers/pci/controller/dwc"}},
         "required": ["pattern"]}},
    {"name": "read", "description": "Read lines of a file in our kernel tree, at most 150 lines per call.",
     "input_schema": {"type": "object", "properties": {
         "path": {"type": "string"}, "start": {"type": "integer", "description": "first line, from 1"},
         "lines": {"type": "integer", "description": "how many lines, at most 150"}}, "required": ["path"]}},
    {"name": "definition", "description": "Body of a C function, macro or struct in our kernel tree, found by name.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"}, "path": {"type": "string", "description": "optional directory to narrow the search"}},
         "required": ["name"]}},
    {"name": "vendor_commits", "description": "Search the messages of the vendor branch commits we track (taken or not), "
                                              "for example a follow-up with 'Fixes: <sha>' or a companion patch.",
     "input_schema": {"type": "object", "properties": {"pattern": {"type": "string", "description": "extended regex on the message"}},
                      "required": ["pattern"]}},
    {"name": "mainline_commits", "description": "Search mainline Linux (torvalds/linux) commits by text, for example a function "
                                                "name, a subject or 'Fixes: <sha12>'. Returns up to 10 commits, newest first.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "mainline_commit", "description": "Message and changed lines of one mainline commit by sha.",
     "input_schema": {"type": "object", "properties": {"sha": {"type": "string"}}, "required": ["sha"]}},
]


def _github(path: str, params: dict | None = None) -> dict:
    url = f"https://api.github.com/{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    headers = {"accept": "application/vnd.github+json", "user-agent": "qlp"}
    if os.environ.get("GH_TOKEN"):
        headers["authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code != 401 or "authorization" not in headers:
            raise
        headers.pop("authorization")  # the app token lasts one hour, a long run goes on without it
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
            return json.loads(r.read())


BLOCKED_HOSTS = ("kernel.org",)  # lore and git.kernel.org sit behind Anubis, we do not fetch around it
_WEB: dict[str, tuple[mcp.Server, dict]] = {}  # our tool name -> (server, MCP tool spec), filled once per run
_WEB_LOCK = threading.Lock()
_WEB_STATE = {"ready": False, "used": 0}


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

    def __init__(self, work: Path, vendor_range: str = "", web: dict | None = None, web_limit: int = 0):
        self.work = work.resolve()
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
        return TOOLS + extra

    def _web_call(self, ours: str, args: dict) -> str:
        server, spec = self.web[ours]
        text = json.dumps(args).lower()
        if ours == "web_read" and any(h in text for h in BLOCKED_HOSTS):
            return "kernel.org pages are not read by this tool, use mainline_commits or mainline_commit"
        with _WEB_LOCK:
            if _WEB_STATE["used"] >= self.web_limit:
                return "no web calls left in this run"
            _WEB_STATE["used"] += 1
        try:
            out = server.call(spec["name"], args)
        except mcp.MCPError as e:
            return f"web tool failed: {e}"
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
        if name in self.web:
            out = self._web_call(name, args)
            self.log.append(f"{name} {' '.join(str(v) for v in args.values())}"[:120])
            return out
        try:
            out = getattr(self, f"_{name}")(**{k: v for k, v in args.items() if k in ("pattern", "path", "start", "lines", "name", "query", "sha")})
        except (TypeError, AttributeError):
            out = f"unknown tool or bad arguments: {name} {args}"
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
            out = f"error: {e}"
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


    def _vendor_commits(self, pattern: str) -> str:
        if not self.vendor_range:
            return "vendor branch not available in this run"
        r = subprocess.run(["git", "log", "--format=%h %s", "-E", "-i", f"--grep={pattern}", self.vendor_range],
                           cwd=self.work, capture_output=True, text=True, timeout=60)
        hits = r.stdout.splitlines()
        return "\n".join(hits[:30]) + (f"\n... {len(hits) - 30} more" if len(hits) > 30 else "") if hits else "no match"

    def _mainline_commits(self, query: str) -> str:
        data = _github("search/commits", {"q": f"repo:torvalds/linux {query}", "per_page": 10, "sort": "committer-date"})
        items = data.get("items", [])
        if not items:
            return "no match in mainline"
        return "\n".join(f"{i['sha'][:12]} {i['commit']['committer']['date'][:10]} {i['commit']['message'].splitlines()[0]}"
                         for i in items) + f"\n({data.get('total_count', len(items))} matches)"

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


def complete(cfg: AIConfig, system: str, prompt: str, *, tools: Toolbox, max_turns: int, allow: Callable[[int], str | None],
             max_tokens: int = 16000, model: str | None = None, thinking: str | None = None, effort: str | None = None) -> Reply:
    """Loop until the model answers without asking for a tool. The last turn asks for the answer."""
    if cfg.api != "anthropic":
        raise ProviderError("tools need the anthropic api")
    if not cfg.api_key:
        raise ProviderError(f"{cfg.api_key_env} is not set")
    model = model or cfg.model
    start = time.monotonic()
    auth = {"x-api-key": cfg.api_key} if cfg.auth == "x-api-key" else {"authorization": f"Bearer {cfg.api_key}"}
    headers = {**auth, "anthropic-version": "2023-06-01", **cfg.extra_headers}
    messages: list[dict] = [{"role": "user", "content": prompt}]
    usage = {"input": 0, "output": 0, "cached": 0}
    reasoning, turns, data = [], 0, {}
    while True:
        stop = allow(turns)
        if stop:
            raise Deferred(stop)
        body = {"model": model, "max_tokens": max_tokens, "system": [{"type": "text", "text": system}],
                "messages": messages, "tools": tools.specs()}
        if effort and effort != "default":
            body["output_config"] = {"effort": effort}
        if thinking == "disabled":
            body["thinking"] = {"type": "disabled"}
        data = _post(f"{cfg.base_url.rstrip('/')}/v1/messages", headers, body, cfg.timeout_s)
        turns += 1
        for k, v in _usage("anthropic", data.get("usage") or {}).items():
            usage[k] += v
        content = data.get("content") or []
        reasoning += [b.get("thinking", "") for b in content if b.get("type") == "thinking"]
        calls = [b for b in content if b.get("type") == "tool_use"]
        if data.get("stop_reason") != "tool_use" or not calls:
            break
        messages.append({"role": "assistant", "content": content})
        results = [{"type": "tool_result", "tool_use_id": b["id"], "content": tools.run(b.get("name", ""), b.get("input") or {})}
                   for b in calls]
        if turns >= max_turns:
            results.append({"type": "text", "text": "No more tool calls are available. Reply now with the JSON object only."})
        messages.append({"role": "user", "content": results})
        if turns > max_turns:
            break
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    return Reply(text=text, model=data.get("model", model), usage=usage, duration_s=round(time.monotonic() - start, 1),
                 truncated=data.get("stop_reason") == "max_tokens", reasoning="\n".join(reasoning), calls=turns,
                 tool_log=list(tools.log))
