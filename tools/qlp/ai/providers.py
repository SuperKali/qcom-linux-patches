"""Single-turn calls to any Anthropic-compatible or OpenAI-compatible endpoint, stdlib only."""

from __future__ import annotations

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


RETRY_WAITS = (15, 30, 60, 120, 240)  # seconds, about 8 minutes in all before the task waits for the next run
QUOTA_WORDS = ("quota", "usage limit", "insufficient", "balance", "1308", "1113")


def _quota(detail: str) -> bool:
    """The plan window or balance is used up: waiting minutes does not help."""
    low = detail.lower()
    return any(w in low for w in QUOTA_WORDS)


def _post(url: str, headers: dict, body: dict, timeout: int, sleep=time.sleep) -> dict:
    """POST with retries: rate limits (Z.ai 1302), overloads and network errors wait and try again."""
    data = json.dumps(body).encode()
    for attempt in range(len(RETRY_WAITS) + 1):
        req = urllib.request.Request(url, data=data, headers={"content-type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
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
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == len(RETRY_WAITS):
                raise Deferred(f"network: {e}") from None
            wait = RETRY_WAITS[attempt]
        sleep(min(wait, 300) + random.uniform(0, wait / 4))
    raise Deferred("retries exhausted")


def _usage(api: str, u: dict) -> dict:
    if api == "anthropic":
        return {"input": u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0),
                "output": u.get("output_tokens", 0), "cached": u.get("cache_read_input_tokens", 0)}
    return {"input": u.get("prompt_tokens", 0), "output": u.get("completion_tokens", 0),
            "cached": (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0)}


def complete(cfg: AIConfig, system: str, prompt: str, max_tokens: int = 4000, model: str | None = None,
             thinking: str | None = None, effort: str | None = None) -> Reply:
    if not cfg.api_key:
        raise ProviderError(f"{cfg.api_key_env} is not set")
    model = model or cfg.model
    thinking = thinking or (cfg.thinking if isinstance(cfg.thinking, str) else "default")
    if not model:
        raise ProviderError("no model configured, set model in ai.yaml or QLP_AI_MODEL")
    start = time.monotonic()
    base = cfg.base_url.rstrip("/")
    if cfg.api == "anthropic":
        auth = {"x-api-key": cfg.api_key} if cfg.auth == "x-api-key" else {"authorization": f"Bearer {cfg.api_key}"}
        sys_block = {"type": "text", "text": system}
        if cfg.prompt_cache:
            sys_block["cache_control"] = {"type": "ephemeral"}
        body = {"model": model, "max_tokens": max_tokens, "system": [sys_block], "messages": [{"role": "user", "content": prompt}]}
        if thinking == "disabled":
            body["thinking"] = {"type": "disabled"}
        elif thinking == "enabled":
            body["thinking"] = {"type": "enabled", "budget_tokens": max(1024, max_tokens // 2)}
        if effort and effort != "default":
            if cfg.effort_field == "output_config":
                body["output_config"] = {"effort": effort}
            else:
                body["reasoning_effort"] = effort
        data = _post(f"{base}/v1/messages", {**auth, "anthropic-version": "2023-06-01", **cfg.extra_headers}, body, cfg.timeout_s)
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        truncated = data.get("stop_reason") == "max_tokens"
        reasoning = "".join(b.get("thinking", "") for b in data.get("content", []) if b.get("type") == "thinking")
    else:
        body = {"model": model, cfg.max_tokens_field: max_tokens,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
        if cfg.json_mode:
            body["response_format"] = {"type": "json_object"}
        if thinking in ("disabled", "enabled"):
            body["thinking"] = {"type": thinking}
        if effort and effort != "default":
            body["reasoning_effort"] = effort
        data = _post(f"{base}/chat/completions", {"authorization": f"Bearer {cfg.api_key}", **cfg.extra_headers}, body, cfg.timeout_s)
        choice = (data.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        truncated = choice.get("finish_reason") == "length"
        reasoning = (choice.get("message") or {}).get("reasoning_content") or ""
    return Reply(text=text, model=data.get("model", model), usage=_usage(cfg.api, data.get("usage") or {}),
                 duration_s=round(time.monotonic() - start, 1), truncated=truncated,
                 reasoning=reasoning)
