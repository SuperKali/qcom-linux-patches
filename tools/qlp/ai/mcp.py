"""Minimal client for remote MCP servers over streamable HTTP (JSON-RPC), stdlib only.

Used for the Z.ai Coding Plan web search and web reader servers. Tool results are web content: data only.
"""

from __future__ import annotations

import http.client
import json
import threading
import urllib.error
import urllib.request

PROTOCOL = "2025-03-26"


class MCPError(Exception):
    def __init__(self, msg: str, code: int = 0):
        super().__init__(msg)
        self.code = code

    @property
    def lost_session(self) -> bool:
        return self.code == 404 or "session" in str(self).lower()


def sse_messages(raw: str) -> list[str]:
    """Data of each server-sent event, multi-line data fields joined with newlines."""
    events, cur = [], []
    for line in raw.splitlines() + [""]:
        if not line.strip():
            if cur:
                events.append("\n".join(cur))
            cur = []
        elif line.startswith("data:"):
            cur.append(line[6:] if line.startswith("data: ") else line[5:])
    return events


class Server:
    def __init__(self, url: str, key: str, timeout: int = 60):
        self.url, self.key, self.timeout = url, key, timeout
        self.session = ""
        self.tools: dict[str, dict] = {}
        self._id = 0
        self._lock = threading.Lock()

    def _send(self, method: str, params: dict | None = None, notify: bool = False) -> dict:
        with self._lock:
            self._id += 1
            msg = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
            if not notify:
                msg["id"] = self._id
            headers = {"content-type": "application/json", "accept": "application/json, text/event-stream",
                       "authorization": f"Bearer {self.key}", "mcp-protocol-version": PROTOCOL}
            if self.session:
                headers["mcp-session-id"] = self.session
            req = urllib.request.Request(self.url, data=json.dumps(msg).encode(), headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    self.session = r.headers.get("mcp-session-id") or self.session
                    raw = r.read().decode(errors="replace")
                    kind = r.headers.get("content-type", "")
            except urllib.error.HTTPError as e:
                raise MCPError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:200]}", e.code) from None
            except (OSError, http.client.HTTPException) as e:
                raise MCPError(f"network: {type(e).__name__}: {str(e)[:200]}") from None
        if notify or not raw.strip():
            return {}
        if "text/event-stream" in kind:  # take the last JSON-RPC message carried by the stream
            raw = next((d for d in reversed(sse_messages(raw)) if d.lstrip().startswith("{")), "{}")
        try:
            reply = json.loads(raw)
        except json.JSONDecodeError as e:
            raise MCPError(f"reply is not JSON: {e}") from None
        if not isinstance(reply, dict):
            raise MCPError("reply is not a JSON-RPC object")
        if "error" in reply:
            raise MCPError(str(reply["error"])[:300])
        return reply.get("result") or {}

    def connect(self) -> dict[str, dict]:
        """Handshake and list the tools: name -> {description, inputSchema}."""
        self._send("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                  "clientInfo": {"name": "qlp", "version": "1"}})
        self._send("notifications/initialized", notify=True)
        self.tools = {t["name"]: t for t in self._send("tools/list").get("tools", [])}
        return self.tools

    def call(self, name: str, args: dict) -> str:
        try:
            res = self._send("tools/call", {"name": name, "arguments": args})
        except MCPError as e:
            if not e.lost_session:
                raise
            self.session = ""  # the server dropped the session, open a new one and try once more
            self.connect()
            res = self._send("tools/call", {"name": name, "arguments": args})
        parts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
        text = "\n".join(parts) or json.dumps(res.get("structuredContent") or res)[:4000]
        return ("tool error: " if res.get("isError") else "") + text
