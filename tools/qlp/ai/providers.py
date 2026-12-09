"""Single-turn calls to any Anthropic-compatible or OpenAI-compatible endpoint, stdlib only."""

from __future__ import annotations

import http.client
import json
import random
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .config import AIConfig

DEFER_CODES = (408, 429, 500, 502, 503, 504, 529)


class ProviderError(Exception):
    """Unexpected failure: the task goes to needs-human."""


class Deferred(ProviderError):
    """Rate limit, quota, overload or network: retry on a later run, not a failure."""


@dataclass
class Reply:
    text: str
    model: str
    usage: dict = field(default_factory=dict)  # normalized: input, output, cached
    duration_s: float = 0.0
    truncated: bool = False
    reasoning: str = ""  # thinking text when the provider returns it, kept for diagnosis only
    calls: int = 1       # provider calls behind this reply, more than one when the model used tools
    tool_log: list = field(default_factory=list)
    messages: list = field(default_factory=list)  # whole conversation of a tool loop, for one more turn
    stop: str = ""       # stop reason as the provider sent it


RETRY_WAITS = (15, 30, 60, 120, 240)  # seconds, about 8 minutes in all before the task waits for the next run
MAX_WAIT = 300           # cap on one retry sleep, Retry-After included
MAX_CALL_SECONDS = 1200  # one call, retries and sleeps included, never takes longer than this
MIN_ATTEMPT = 60         # an attempt with less time left than this is not started
STARTED = time.time()
TRANSIENT = (OSError, http.client.HTTPException, json.JSONDecodeError)  # OSError covers URLError, timeouts and resets
QUOTA_WORDS = ("quota", "usage limit", "insufficient", "balance", "1308", "1113")


def _quota(detail: str) -> bool:
    """The plan window or balance is used up: waiting minutes does not help."""
    low = detail.lower()
    return any(w in low for w in QUOTA_WORDS)


def run_deadline(cfg: AIConfig) -> float | None:
    """Epoch time after which no retry sleep starts, from run_hours."""
    return STARTED + cfg.run_hours * 3600 if cfg.run_hours else None


def _post(url: str, headers: dict, body: dict, timeout: int, sleep=time.sleep, deadline: float | None = None) -> dict:
    """POST with retries: rate limits (Z.ai 1302), overloads and network errors wait and try again.
    deadline: epoch time of the end of the run, a retry sleep that would cross it defers instead."""
    data = json.dumps(body).encode()
    end = time.monotonic() + MAX_CALL_SECONDS
    for attempt in range(len(RETRY_WAITS) + 1):
        left = end - time.monotonic()
        if left < MIN_ATTEMPT:
            raise Deferred(f"call took over {MAX_CALL_SECONDS} s with retries")
        req = urllib.request.Request(url, data=data, headers={"content-type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=min(timeout, left)) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            retry = e.code in DEFER_CODES and not _quota(detail)
            if not retry or attempt == len(RETRY_WAITS):
                if e.code in DEFER_CODES or _quota(detail) or "rate limit" in detail.lower():
                    raise Deferred(f"HTTP {e.code}: {detail}") from None
                raise ProviderError(f"HTTP {e.code}: {detail}") from None
            after = e.headers.get("retry-after", "") if e.headers else ""
            wait = int(after) if after.isdigit() else RETRY_WAITS[attempt]
        except TRANSIENT as e:  # dropped connections, short reads and non-JSON bodies are network trouble
            if attempt == len(RETRY_WAITS):
                raise Deferred(f"network: {type(e).__name__}: {str(e)[:200]}") from None
            wait = RETRY_WAITS[attempt]
        wait = min(wait, MAX_WAIT)
        pause = wait + random.uniform(0, wait / 4)
        if deadline and time.time() + pause > deadline:
            raise Deferred("run time is up, the retry waits for the next run")
        if time.monotonic() + pause + MIN_ATTEMPT > end:
            raise Deferred(f"call would take over {MAX_CALL_SECONDS} s with retries")
        sleep(pause)
    raise Deferred("retries exhausted")


def _usage(api: str, u: dict) -> dict:
    if api == "anthropic":
        return {"input": u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0),
                "output": u.get("output_tokens", 0), "cached": u.get("cache_read_input_tokens", 0)}
    return {"input": u.get("prompt_tokens", 0), "output": u.get("completion_tokens", 0),
            "cached": (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0)}


def _thinking(cfg: AIConfig, thinking: str | None) -> str:
    return thinking or (cfg.thinking if isinstance(cfg.thinking, str) else "default")


def _cache_last(messages: list[dict]) -> list[dict]:
    """The conversation with a cache mark on its newest block, so the next turn of a tool loop reads the earlier
    turns from the cache. Earlier marks are dropped: the API takes at most four."""
    out = []
    for i, m in enumerate(messages):
        content = m["content"]
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
        blocks = [{k: v for k, v in b.items() if k != "cache_control"} if isinstance(b, dict) else b for b in blocks]
        if i == len(messages) - 1 and blocks and isinstance(blocks[-1], dict):
            blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
        out.append({**m, "content": blocks})
    return out


def anthropic_body(cfg: AIConfig, model: str, system: str, messages: list[dict], max_tokens: int, *,
                   thinking: str | None = None, effort: str | None = None, tools: list[dict] | None = None) -> dict:
    """The one Messages API request every caller sends: single calls, tool loops and the probe."""
    sys_block = {"type": "text", "text": system}
    if cfg.prompt_cache:
        sys_block["cache_control"] = {"type": "ephemeral"}  # tools come before the system prompt, this mark covers both
    body = {"model": model, "max_tokens": max_tokens, "system": [sys_block],
            "messages": _cache_last(messages) if cfg.prompt_cache and tools else messages}
    if tools:
        body["tools"] = tools
    mode = _thinking(cfg, thinking)
    if mode == "disabled":
        body["thinking"] = {"type": "disabled"}
    elif mode == "enabled":
        body["thinking"] = {"type": "enabled", "budget_tokens": max(1024, max_tokens // 2)}
    if effort and effort != "default":
        if cfg.effort_field == "output_config":
            body["output_config"] = {"effort": effort}
        else:
            body["reasoning_effort"] = effort
    return body


def anthropic_send(cfg: AIConfig, body: dict) -> dict:
    auth = {"x-api-key": cfg.api_key} if cfg.auth == "x-api-key" else {"authorization": f"Bearer {cfg.api_key}"}
    return _post(f"{cfg.base_url.rstrip('/')}/v1/messages", {**auth, "anthropic-version": "2023-06-01", **cfg.extra_headers},
                 body, cfg.timeout_s, deadline=run_deadline(cfg))


def check(cfg: AIConfig, model: str | None) -> str:
    if not cfg.api_key:
        raise ProviderError(f"{cfg.api_key_env} is not set")
    model = model or cfg.model
    if not model:
        raise ProviderError("no model configured, set model in ai.yaml or QLP_AI_MODEL")
    return model


def complete(cfg: AIConfig, system: str, prompt: str, max_tokens: int = 4000, model: str | None = None,
             thinking: str | None = None, effort: str | None = None) -> Reply:
    model = check(cfg, model)
    start = time.monotonic()
    if cfg.api == "anthropic":
        data = anthropic_send(cfg, anthropic_body(cfg, model, system, [{"role": "user", "content": prompt}], max_tokens,
                                                  thinking=thinking, effort=effort))
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        stop = data.get("stop_reason") or ""
        truncated = stop == "max_tokens"
        reasoning = "".join(b.get("thinking", "") for b in data.get("content", []) if b.get("type") == "thinking")
    else:
        body = {"model": model, cfg.max_tokens_field: max_tokens,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
        if cfg.json_mode:
            body["response_format"] = {"type": "json_object"}
        mode = _thinking(cfg, thinking)
        if mode in ("disabled", "enabled"):
            body["thinking"] = {"type": mode}
        if effort and effort != "default":
            body["reasoning_effort"] = effort
        data = _post(f"{cfg.base_url.rstrip('/')}/chat/completions", {"authorization": f"Bearer {cfg.api_key}", **cfg.extra_headers},
                     body, cfg.timeout_s, deadline=run_deadline(cfg))
        choice = (data.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        stop = choice.get("finish_reason") or ""
        truncated = stop == "length"
        reasoning = (choice.get("message") or {}).get("reasoning_content") or ""
    return Reply(text=text, model=data.get("model", model), usage=_usage(cfg.api, data.get("usage") or {}),
                 duration_s=round(time.monotonic() - start, 1), truncated=truncated, reasoning=reasoning, stop=stop)
