"""Multi-turn calls with a read-only shell and GitHub lookups, so the model checks code instead of guessing it.

Anthropic Messages API only. Every turn is one provider call and counts against the budget.
Tool output is file content from vendor trees: it goes back wrapped in the prompt's nonce data blocks, never as instructions.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from .. import log
from ..layout import REPO_ROOT
from . import lookups, mcp, quota, sandbox
from .config import AIConfig
from .providers import Deferred, ProviderError, Reply, _usage, anthropic_body, anthropic_send, check

MAX_HISTORY_CHARS = 2500
MAX_MAINLINE_HITS = 8
MAX_MAINLINE_LINES = 400
GITHUB_DOWN = "GitHub lookup unavailable (rate limited), do not retry it in this call"
ELIDED = "[output removed to keep the conversation inside the context window, run the command again if you need it]"
TOOLS = [
    {"name": "mainline_commits", "description": "Search mainline Linux (torvalds/linux) on GitHub by text, for example a "
                                                "function name, a subject or 'Fixes: <sha12>'. Up to 8 commits, newest first.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "mainline_commit", "description": "Message and changed lines of one mainline commit by sha, from GitHub.",
     "input_schema": {"type": "object", "properties": {"sha": {"type": "string"}}, "required": ["sha"]}},
    {"name": "github_search", "description": "Search all of GitHub: kind 'commits' (messages, for example a subject or a "
                                             "function name) or 'code' (file contents, qualifiers like repo:, path: and "
                                             "language: work). Finds the same change in other distributions and vendor "
                                             "kernels. Up to 10 hits.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"},
                                                       "kind": {"type": "string", "enum": ["commits", "code"]}},
                      "required": ["query"]}},
    {"name": "patchwork_search", "description": "Search patches posted to a kernel mailing list on patchwork.kernel.org "
                                                "by words of their subject. Every revision is listed with its state "
                                                "(new, superseded, accepted, changes-requested) and series version, newest "
                                                "first. project defaults to linux-arm-msm, others: devicetree, linux-media, "
                                                "dri-devel, alsa-devel, linux-clk, linux-pci, linux-usb, linux-phy, linux-pm, "
                                                "linux-remoteproc, linux-arm-kernel, netdevbpf, ath11k, bluetooth.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}, "project": {"type": "string"}},
                      "required": ["query"]}},
    {"name": "patchwork_patch", "description": "One patchwork patch by id: message, files, series and every review reply "
                                               "on the list. Use it to see what maintainers asked for and whether a "
                                               "newer revision exists.",
     "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
]
ARMBIAN_TOOL = {"name": "armbian_history", "description": "Commits and pull requests in armbian/build that added or changed "
                                                          "one of our patch files, with their descriptions: why the patch exists.",
                "input_schema": {"type": "object", "properties": {"patch": {"type": "string", "description": "patch file name"}},
                                 "required": ["patch"]}}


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


BLOCKED_HOSTS = lookups.BLOCKED
_WEB: dict[str, tuple[mcp.Server, dict]] = {}  # our tool name -> (server, MCP tool spec), filled once per run
_WEB_LOCK = threading.Lock()
_WEB_STATE = {"ready": False, "used": 0, "tried": 0}  # used: successful calls, tried: every attempt


def web_tools(cfg: AIConfig) -> dict[str, tuple[mcp.Server, dict]]:
    """The page reader, and the Z.ai MCP search when web_tools is on. A server that fails is left out."""
    with _WEB_LOCK:
        if _WEB_STATE["ready"]:
            return _WEB
        _WEB_STATE["ready"] = True
        if cfg.web_read == "local":
            _WEB["web_read"] = (lookups.Reader(), lookups.READER_SPEC)
        if not cfg.web_tools or not cfg.api_key:
            return _WEB
        _WEB_STATE["cfg"] = cfg
        remote = {"web_search": (cfg.mcp_web_search, "webSearchPrime")}
        if cfg.web_read == "zai":
            remote["web_read"] = (cfg.mcp_web_reader, "webReader")
        for ours, (url, name) in remote.items():
            if not url:
                continue
            try:
                server = mcp.Server(url, cfg.api_key)
                tools = server.connect()
                spec = tools.get(name) or next(iter(tools.values()), None)
                if spec:
                    _WEB[ours] = (server, spec)
            except mcp.MCPError:
                pass
        return _WEB


class Toolbox:
    """The shell, GitHub lookups and the web tools one task may use."""

    def __init__(self, work: Path, vendor_range: str = "", web: dict | None = None, web_limit: int = 0,
                 series: str = "", armbian_dir: str = "", repo: Path | None = None, notes: str = ""):
        self.work = work.resolve()
        self.series = series            # commit with our whole series, one commit per patch
        self.armbian_dir = armbian_dir  # patch folder in armbian/build, for example patch/kernel/archive/sm8750-7.3
        self.vendor_range = vendor_range  # base..tip of the vendor branch, empty when unknown
        self.repo = (repo or REPO_ROOT).resolve()
        self.notes = notes              # extra refs for the sh tool description
        self.web = web or {}
        self.web_limit = web_limit       # web calls per run, 0 for no limit
        self.cfg_quota = _WEB_STATE.get("cfg")
        self.log: list[str] = []

    def layout(self) -> str:
        """Where things are, for the sh tool description."""
        rows = [f"- working directory: our kernel tree, {self.work}. HEAD is the tree under review, with our patches applied."]
        if self.series:
            rows.append(f"- {self.series}: our whole series, one commit per patch file, subject 'patch: <file>'. "
                        f"`git blame {self.series[:12]} -- <file>` tells which of our patches added a line.")
        if self.vendor_range:
            rows.append(f"- {self.vendor_range}: the vendor branch we track. `git log {self.vendor_range}` lists every "
                        "commit on it, taken or not, `git show <sha>` opens one.")
        rows.append(f"- {self.repo}: our patch repository. families/<family>/family.yaml, "
                    "families/<family>/targets/<target>/archive/*.patch (the series), kernel.config, dt/ and overlay/, "
                    "decisions/<family>/<target>.yaml (commits a maintainer skipped or took, with the reason).")
        if self.notes:
            rows.append(self.notes)
        return "\n".join(rows)

    def specs(self) -> list[dict]:
        sh = {"name": "sh", "description": "Run one read-only bash command and get its output. Use it like a maintainer "
              "at a terminal: git log, show, grep, blame, diff and describe, grep, rg, sed -n, awk, find, and any other "
              "program on the runner. Commands start in the working directory below. Nothing can be written and there is no network. Output over "
              f"{sandbox.MAX_OUTPUT} characters is cut, so narrow searches with paths and patterns.\n" + self.layout(),
              "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}
        extra = []
        for ours, (_, spec) in self.web.items():
            hint = (" Pages on kernel.org (lore, git.kernel.org) cannot be read: patchwork_search has the list "
                    "patches and their review, mainline_commits the merged commits." if ours == "web_read" else
                    " For what the trees, patchwork and github_search cannot answer: a datasheet, a bug report, a forum thread.")
            extra.append({"name": ours, "description": (spec.get("description") or ours)[:400] + hint,
                          "input_schema": spec.get("inputSchema") or {"type": "object", "properties": {}}})
        return [*([sh] if sandbox.available() else []), *TOOLS, *([ARMBIAN_TOOL] if self.armbian_dir else []), *extra]

    def _web_call(self, ours: str, args: dict) -> str:
        server, spec = self.web[ours]
        text = json.dumps(args).lower()
        if ours == "web_read" and any(h in text for h in BLOCKED_HOSTS):
            return "kernel.org pages are not read by this tool, use patchwork_search or mainline_commits"
        if not getattr(server, "metered", True):
            try:
                return sandbox.clip(server.call(spec["name"], args))
            except Exception as e:  # any failure goes back to the model as text, the run goes on
                return f"web tool failed: {type(e).__name__}: {str(e)[:200]}"
        with _WEB_LOCK:
            cap = self._web_cap()
            if cap == 0 and _WEB_STATE.get("share") == 0:
                return "no web calls left this month above the reserve"
            if cap is not None and (_WEB_STATE["used"] >= cap or _WEB_STATE["tried"] >= 2 * cap):
                return "no web calls left in this run"
            _WEB_STATE["tried"] += 1
        try:
            out = server.call(spec["name"], args)
        except Exception as e:  # any failure goes back to the model as text, the run goes on
            return f"web tool failed: {type(e).__name__}: {str(e)[:200]}"
        if not out.startswith("tool error: "):
            with _WEB_LOCK:
                _WEB_STATE["used"] += 1
        return sandbox.clip(out)

    def _web_cap(self) -> int | None:
        """Web calls this run may make, None for no limit. The quota share is read once per run, under _WEB_LOCK."""
        if "share" not in _WEB_STATE and self.cfg_quota is not None:
            got = quota.web_share(self.cfg_quota)
            if got is not None:
                _WEB_STATE["share"] = got[0]
                log.info(f"web calls for this job: {got[0]} ({got[1]})")
        caps = [c for c in (self.web_limit or None, _WEB_STATE.get("share")) if c is not None]
        return min(caps) if caps else None

    def run(self, name: str, args: dict, timeout: int | None = None) -> str:
        """Run one tool. Never raises: any failure is returned to the model as text."""
        if not isinstance(args, dict):
            args = {}
        if name in self.web:
            out = self._web_call(name, args)
        elif name == "sh":
            out = sandbox.run(str(args.get("command", "")), self.work,
                              timeout=max(5, min(sandbox.TIMEOUT_S, timeout)) if timeout else sandbox.TIMEOUT_S)
        else:
            try:
                out = getattr(self, f"_{name}")(**{k: v for k, v in args.items() if k in ("query", "sha", "patch", "kind", "project", "id")})
            except (TypeError, AttributeError):
                out = f"unknown tool or bad arguments: {name} {args}"
            except GitHubUnavailable:
                out = GITHUB_DOWN
            except Exception as e:
                out = f"error: {type(e).__name__}: {str(e)[:200]}"
        self.log.append(f"{name} {' '.join(str(v) for v in args.values())}"[:200])
        return out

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

    def _mainline_commits(self, query: str) -> str:
        data = _github("search/commits", {"q": f"repo:torvalds/linux {query}", "per_page": MAX_MAINLINE_HITS,
                                         "sort": "committer-date"})
        items = data.get("items", [])
        if not items:
            return "no match in mainline"
        return "\n".join(f"{i['sha'][:12]} {i['commit']['committer']['date'][:10]} {i['commit']['message'].splitlines()[0]}"
                         for i in items[:MAX_MAINLINE_HITS]) + f"\n({data.get('total_count', len(items))} matches)"

    def _github_search(self, query: str, kind: str = "commits") -> str:
        if kind not in ("commits", "code"):
            return "kind must be commits or code"
        data = _github(f"search/{kind}", {"q": query, "per_page": 10})
        items = data.get("items", [])
        if not items:
            return "no match on GitHub"
        if kind == "code":
            rows = [f"{i['repository']['full_name']} {i['path']}" for i in items]
        else:
            rows = [f"{i['repository']['full_name']} {i['sha'][:12]} {i['commit']['committer']['date'][:10]} "
                    f"{i['commit']['message'].splitlines()[0]}" for i in items]
        return "\n".join(rows) + f"\n({data.get('total_count', len(items))} matches)"

    def _patchwork_search(self, query: str, project: str = "linux-arm-msm") -> str:
        return lookups.patchwork_search(query, project)

    def _patchwork_patch(self, id: int | str) -> str:
        return sandbox.clip(lookups.patchwork_patch(id))

    def _mainline_commit(self, sha: str) -> str:
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha or ""):
            return "sha must be hex"
        c = _github(f"repos/torvalds/linux/commits/{sha}")
        lines = [c["commit"]["message"].strip(), ""]
        for f in c.get("files", []):
            lines.append(f"--- {f['filename']}")
            lines += [l for l in (f.get("patch") or "").splitlines() if l.startswith(("@@", "+", "-"))]
        extra = len(lines) - MAX_MAINLINE_LINES
        return "\n".join(lines[:MAX_MAINLINE_LINES]) + (f"\n... {extra} more lines" if extra > 0 else "")


_TOOL_CHOICE = {"ok": True}  # cleared when the endpoint refuses tool_choice none


COMPACT_ASK = ("Pause the investigation. Earlier turns are about to be removed to free the context window. Write notes "
               "for yourself to continue from: what you are deciding, each command that mattered with the output lines "
               "that matter, what each one showed, and what is still open. Plain text, no JSON, no tool calls.")
RESUME = ("Your earlier turns were replaced by your own notes, in the data block above. Continue from them: run more "
          "commands if something is still open, then answer.")


def _elide(messages: list[dict], limit: int) -> None:
    """Blank the oldest lookup output past limit characters, keeping the last two rounds."""
    size = len(json.dumps(messages))
    rounds = [m for m in messages if m["role"] == "user" and isinstance(m["content"], list)]
    for m in rounds[:-2]:
        if size <= limit:
            return
        for block in m["content"]:
            if block.get("type") == "tool_result" and block.get("content") != ELIDED:
                size -= len(json.dumps(block.get("content", ""))) - len(ELIDED)
                block["content"] = ELIDED


def compact(cfg: AIConfig, model: str, system: str, messages: list[dict], specs: list[dict], nonce: str, *,
            thinking: str | None, effort: str | None, meter: dict, usage: dict) -> list[dict]:
    """The model's notes on its investigation replace the turns, as a data block. Falls back to _elide."""
    last = messages[-1]
    ask = {"role": "user", "content": [*last["content"], {"type": "text", "text": COMPACT_ASK}]} \
        if last["role"] == "user" and isinstance(last["content"], list) else None
    body = anthropic_body(cfg, model, system, messages[:-1] + [ask] if ask else messages + [{"role": "user", "content": COMPACT_ASK}],
                          32000, thinking=thinking, effort=effort, tools=specs)
    if _TOOL_CHOICE["ok"]:
        body["tool_choice"] = {"type": "none"}
    meter["calls"] = meter.get("calls", 0) + 1
    try:
        data = anthropic_send(cfg, body)
    except Deferred:
        raise
    except ProviderError:
        _elide(messages, cfg.context_tokens * 2)
        return messages
    for k, v in _usage("anthropic", data.get("usage") or {}).items():
        usage[k] = usage.get(k, 0) + v
    notes = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
    if not notes:
        _elide(messages, cfg.context_tokens * 2)
        return messages
    return [messages[0], {"role": "assistant", "content": [{"type": "text", "text": "I investigated part of this already."}]},
            {"role": "user", "content": data_block(nonce, "notes", notes) + "\n\n" + RESUME}]


def complete(cfg: AIConfig, system: str, prompt: str, *, tools: Toolbox, max_turns: int, allow: Callable[[int], str | None],
             max_tokens: int = 16000, model: str | None = None, thinking: str | None = None, effort: str | None = None,
             nonce: str = "", meter: dict | None = None, history: list | None = None, max_tools_per_turn: int = 0) -> Reply:
    """Loop until the model answers, cfg.task_minutes pass or allow(n) stops it. max_turns 0: no limit, -1: answer now.
    meter gets calls and usage after every call, history replaces the prompt for a retry after a bad reply."""
    if cfg.api != "anthropic":
        raise ProviderError("tools need the anthropic api")
    model = check(cfg, model)
    nonce = nonce or secrets.token_hex(6)
    meter = meter if meter is not None else {}
    start = time.monotonic()
    deadline = start + cfg.task_minutes * 60 if cfg.task_minutes else None
    messages: list[dict] = list(history) if history else [{"role": "user", "content": prompt}]
    usage = meter.setdefault("usage", {"input": 0, "output": 0, "cached": 0})
    reasoning, turns, data = [], 0, {}
    final, last_input, compactions = max_turns < 0, 0, 0
    while True:
        stop = allow(turns + compactions)
        if stop:
            raise Deferred(stop)
        if last_input and cfg.context_tokens and last_input >= cfg.context_tokens * cfg.compact_at:
            messages = compact(cfg, model, system, messages, tools.specs(), nonce, thinking=thinking, effort=effort,
                               meter=meter, usage=usage)
            tools.log.append("(the conversation was compacted into notes)")
            last_input, compactions = 0, compactions + 1
            stop = allow(turns + compactions)
            if stop:
                raise Deferred(stop)
        body = anthropic_body(cfg, model, system, messages, max_tokens, thinking=thinking, effort=effort, tools=tools.specs())
        if final and _TOOL_CHOICE["ok"]:
            body["tool_choice"] = {"type": "none"}
        try:
            data = anthropic_send(cfg, body)
        except ProviderError as e:
            if "tool_choice" not in body or isinstance(e, Deferred) or "tool_choice" not in str(e):
                raise
            _TOOL_CHOICE["ok"] = False  # endpoint without tool_choice none, the closing text alone asks for the answer
            body.pop("tool_choice")
            data = anthropic_send(cfg, body)
        turns += 1
        meter["calls"] = meter.get("calls", 0) + 1
        step = _usage("anthropic", data.get("usage") or {})
        last_input = step.get("input", 0) + step.get("output", 0)
        for k, v in step.items():
            usage[k] = usage.get(k, 0) + v
        content = data.get("content") or []
        reasoning += [b.get("thinking", "") for b in content if b.get("type") == "thinking"]
        calls = [b for b in content if b.get("type") == "tool_use"]
        if data.get("stop_reason") != "tool_use" or not calls or final:
            break
        messages.append({"role": "assistant", "content": content})
        results = []
        for i, b in enumerate(calls):
            left = deadline - time.monotonic() if deadline else None
            if max_tools_per_turn and i >= max_tools_per_turn:
                out = f"limit reached: at most {max_tools_per_turn} lookups per turn, this one was not run"
            elif left is not None and left <= 0:
                out = "time for lookups is over, this one was not run"
            else:
                out = tools.run(b.get("name", ""), b.get("input") or {}, timeout=int(left) if left is not None else None)
            results.append({"type": "tool_result", "tool_use_id": b["id"], "content": data_block(nonce, b.get("name", ""), out)})
        last_input += sum(len(r["content"]) for r in results) // 3  # about 3 characters per token
        final = bool(max_turns > 0 and turns >= max_turns) or bool(deadline and time.monotonic() > deadline)
        if final:
            results.append({"type": "text", "text": "Time for lookups is over. Reply now with the JSON object only."})
        messages.append({"role": "user", "content": results})
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    convo = messages + [{"role": "assistant", "content": [{"type": "text", "text": text or "(no answer)"}]}]
    return Reply(text=text, model=data.get("model", model), usage=dict(usage), duration_s=round(time.monotonic() - start, 1),
                 truncated=data.get("stop_reason") == "max_tokens", reasoning="\n".join(reasoning), calls=turns + compactions,
                 stop=data.get("stop_reason") or "",
                 tool_log=list(tools.log), messages=convo)
