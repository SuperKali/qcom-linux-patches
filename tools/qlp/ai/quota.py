"""Provider quota read from its API: the 5-hour token window and the monthly web calls."""

from __future__ import annotations

import datetime as dt
import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlparse

from .config import AIConfig

TTL_S = 60
_LOCK = threading.Lock()
_CACHE: dict = {"at": 0.0, "value": None}


@dataclass
class Quota:
    window_pct: int | None = None          # share of the 5-hour token window in use
    window_reset: dt.datetime | None = None
    web_left: int | None = None            # web search and reader calls left this month
    web_reset: dt.datetime | None = None

    def describe(self) -> str:
        parts = []
        if self.window_pct is not None:
            parts.append(f"5-hour window {self.window_pct}% used" + (f", resets {_hhmm(self.window_reset)}" if self.window_reset else ""))
        if self.web_left is not None:
            parts.append(f"{self.web_left} web calls left this month")
        return ", ".join(parts) or "quota unknown"


def _hhmm(t: dt.datetime | None) -> str:
    return f"{t:%Y-%m-%d %H:%M} UTC" if t else "-"


def _time(ms) -> dt.datetime | None:
    if not ms:
        return None
    ms = float(ms)
    return dt.datetime.fromtimestamp(ms / 1000 if ms > 1e10 else ms, dt.timezone.utc)


def url(cfg: AIConfig) -> str:
    if cfg.quota_url:
        return cfg.quota_url
    host = urlparse(cfg.base_url).netloc
    return f"https://{host}/api/monitor/usage/quota/limit" if host.endswith("z.ai") else ""


def parse(data: dict) -> Quota:
    q = Quota()
    for lim in (data.get("data") or {}).get("limits") or []:
        if lim.get("type") == "TOKENS_LIMIT" and lim.get("unit") == 3:
            q.window_pct = int(lim.get("percentage") or 0)
            q.window_reset = _time(lim.get("nextResetTime"))
        elif lim.get("type") == "TIME_LIMIT" and lim.get("remaining") is not None:
            q.web_left = int(lim["remaining"])
            q.web_reset = _time(lim.get("nextResetTime"))
    return q


def fetch(cfg: AIConfig, fresh: bool = False) -> Quota | None:
    """The quota, at most TTL_S old, None without a quota API."""
    where = url(cfg)
    if not where or not cfg.api_key:
        return None
    with _LOCK:
        if not fresh and time.monotonic() - _CACHE["at"] < TTL_S:
            return _CACHE["value"]
        req = urllib.request.Request(where, headers={"authorization": f"Bearer {cfg.api_key}", "accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                value = parse(json.loads(r.read()))
        except (OSError, urllib.error.URLError, ValueError):
            return _CACHE["value"]  # retried on the next call, the provider's refusal is the hard stop
        _CACHE.update(at=time.monotonic(), value=value)
        return value


def stop_reason(cfg: AIConfig) -> str | None:
    """Why the next call should wait for the next window, or None."""
    q = fetch(cfg)
    if q and q.window_pct is not None and cfg.quota_stop_at and q.window_pct >= cfg.quota_stop_at:
        return f"Z.ai 5-hour window at {q.window_pct}%, the rest waits for the reset at {_hhmm(q.window_reset)}"
    return None


def web_exhausted(cfg: AIConfig) -> bool:
    q = fetch(cfg)
    return bool(q and q.web_left is not None and q.web_left <= 0)
