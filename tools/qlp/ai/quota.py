"""Provider quota read from its API: the 5-hour token window and the monthly web calls."""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlparse

from .config import AIConfig

TTL_S = 60
_LOCK = threading.Lock()
_CACHE: dict = {"at": None, "value": None}  # monotonic time counts from boot, a fresh runner is under TTL_S


@dataclass
class Quota:
    window_pct: int | None = None          # share of the 5-hour token window in use
    window_reset: dt.datetime | None = None
    web_left: int | None = None            # web search and reader calls left this month
    web_total: int | None = None           # web calls the plan grants per month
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
            q.web_total = int(lim["usage"]) if lim.get("usage") is not None else None
            q.web_reset = _time(lim.get("nextResetTime"))
    return q


def fetch(cfg: AIConfig, fresh: bool = False) -> Quota | None:
    """The quota, at most TTL_S old, None without a quota API."""
    where = url(cfg)
    if not where or not cfg.api_key:
        return None
    with _LOCK:
        if not fresh and _CACHE["at"] is not None and time.monotonic() - _CACHE["at"] < TTL_S:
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


def web_share(cfg: AIConfig, now: dt.datetime | None = None) -> tuple[int, str] | None:
    """Web calls one job may spend: what is left above the reserve, spread over the days to the reset and the jobs of a
    run, with the reason. None when the quota is unknown."""
    q = fetch(cfg)
    if not q or q.web_left is None:
        return None
    reserve = (q.web_total or 0) * (100 - cfg.web_stop_at) // 100 if cfg.web_stop_at else 0
    spare = q.web_left - reserve
    now = now or dt.datetime.now(dt.timezone.utc)
    days = max(1, math.ceil((q.web_reset - now).total_seconds() / 86400)) if q.web_reset else 30
    jobs = max(1, int(os.environ.get("QLP_JOBS", "1") or 1))
    share = max(1, spare // (days * jobs)) if spare > 0 else 0
    return share, f"{q.web_left} left, {reserve} kept in reserve, {days} days to the reset, {jobs} jobs"
