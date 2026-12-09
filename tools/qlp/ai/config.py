"""AI settings: ai.yaml in the repo root, overridable with QLP_AI_* environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import yaml

from ..layout import REPO_ROOT

CONFIG_FILE = REPO_ROOT / "ai.yaml"
ENV = {"QLP_AI_MODE": "mode", "QLP_AI_API": "api", "QLP_AI_BASE_URL": "base_url", "QLP_AI_MODEL": "model", "QLP_AI_AUTH": "auth"}


@dataclass
class AIConfig:
    mode: str = "ci"                    # ci: the AI answers when the key is set | off: never
    api: str = "anthropic"              # anthropic (Messages API) | openai (Chat Completions)
    base_url: str = "https://api.anthropic.com"  # anthropic: root without /v1, openai: root including the version
    auth: str = "x-api-key"             # x-api-key | bearer
    model: str = ""                     # default model, used for any task not listed in models
    models: dict = field(default_factory=dict)  # per-task override by schema name: triage, summary, review, resolve, compare
    api_key_env: str = "QLP_AI_API_KEY"  # name of the variable holding the key, never the key itself
    timeout_s: int = 600
    parallel: int = 3                   # AI calls in flight at once for one-commit jobs (review, second assessment pass)
    max_calls_per_run: int = 10
    max_calls_per_window: int = 25      # calls in the rolling provider window
    window_hours: int = 5               # Z.ai Coding Plan quota resets every 5 hours
    run_hours: float = 0                # stop asking after this many hours of a run, 0 for no limit
    review_tools: bool = False          # the review may grep and read our tree and search upstream
    max_tool_turns: int = 8             # provider calls one review may spend on lookups
    max_tools_per_turn: int = 3         # lookups one turn of a review or comparison may run, the rest answer "limit reached"
    compare_max_calls: int = 20         # provider calls the file comparisons (T8) may spend in one run
    compare_tool_turns: int = 4         # lookup turns one comparison may spend
    web_tools: bool = False             # web search and web reader through the provider's MCP servers
    web_calls_per_run: int = 30         # MCP calls have their own monthly quota
    mcp_web_search: str = "https://api.z.ai/api/mcp/web_search_prime/mcp"
    mcp_web_reader: str = "https://api.z.ai/api/mcp/web_reader/mcp"
    max_prompt_kb: int = 60             # bigger prompts go straight to needs-human
    context_lines: int = 20             # lines around each conflict on the first try
    context_lines_retry: int = 80       # one retry when the model answers needs_context
    max_output_tokens: dict = field(default_factory=lambda: {"resolve": 8000, "summary": 6000, "triage": 4000, "review": 4000, "compare": 16000,
                                                             "triage_escalate": 16000, "review_escalate": 24000})
    max_tokens_field: str = "max_tokens"  # some OpenAI models want max_completion_tokens
    prompt_cache: bool = True           # mark the static system prompt as cacheable (Anthropic API)
    thinking: object = "default"        # default | disabled | enabled, or a dict per schema name like models
    effort: object = "default"          # reasoning effort per task (low, high, max on GLM-5.4); default sends nothing
    effort_field: str = "output_config"  # output_config (Anthropic API, also Z.ai /api/anthropic) | reasoning_effort (OpenAI style)
    triage_escalate: str = "high"       # effort for a second look at commits the first pass left unclear, or off
    review_escalate: str = "max"        # effort for a second look at patches the first review flagged, or off
    review_recheck: list = field(default_factory=lambda: ["block"])  # verdicts that get the second look
    json_mode: bool = False             # response_format json_object (OpenAI API, if the endpoint supports it)
    summaries: bool = True              # T4 pull request descriptions, one call per new group
    summary_max_calls: int = 40         # T4 calls per run, so descriptions never take the whole run budget
    bump_max_calls: int = 5             # conflict resolutions (T3) one bump may ask for
    bump_review_max: int = 20           # refreshed or rebased patches of one bump that get an AI review
    triage_batch: int = 10              # commits per assessment call on the first pass
    retry_days: int = 7                 # an answer that failed with the same inputs is asked again after this long
    memo_days: int = 60                 # memo entries no run read for this long are pruned
    prompt_version: str = "v2"
    extra_headers: dict = field(default_factory=dict)

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "")

    def model_for(self, schema_name: str) -> str:
        return self.models.get(schema_name) or self.model

    def thinking_for(self, schema_name: str) -> str:
        if isinstance(self.thinking, dict):
            return self.thinking.get(schema_name, "default")
        return self.thinking

    def effort_for(self, schema_name: str) -> str:
        if isinstance(self.effort, dict):
            return self.effort.get(schema_name, "default")
        return self.effort

    @property
    def run_cap(self) -> int:
        """Calls one job may make: max_calls_per_run, and never more than its share of the window when QLP_JOBS jobs
        run side by side, since parallel jobs cannot see each other's calls."""
        jobs = max(1, int(os.environ.get("QLP_JOBS", "1") or 1))
        return min(self.max_calls_per_run, self.max_calls_per_window // jobs)


def load_config() -> AIConfig:
    data: dict = {}
    if CONFIG_FILE.exists():
        data = yaml.safe_load(CONFIG_FILE.read_text()) or {}
    unknown = set(data) - set(AIConfig.__dataclass_fields__)
    if unknown:
        raise SystemExit(f"ai.yaml: unknown keys {', '.join(sorted(unknown))}")
    cfg = AIConfig(**data)
    for var, attr in ENV.items():
        if os.environ.get(var):
            setattr(cfg, attr, os.environ[var])
    modes = cfg.thinking.values() if isinstance(cfg.thinking, dict) else [cfg.thinking]
    bad = [m for m in modes if m not in ("default", "disabled", "enabled")]
    if bad:
        raise SystemExit(f"ai.yaml: thinking must be default, disabled or enabled, not {bad[0]!r}")
    efforts = list(cfg.effort.values() if isinstance(cfg.effort, dict) else [cfg.effort])
    efforts += [e for e in (cfg.triage_escalate, cfg.review_escalate) if e != "off"]
    bad = [e for e in efforts if e not in ("default", "none", "minimal", "low", "medium", "high", "xhigh", "max")]
    if bad:
        raise SystemExit(f"ai.yaml: unknown effort {bad[0]!r}")
    if set(cfg.review_recheck) - {"concern", "block"}:
        raise SystemExit("ai.yaml: review_recheck takes concern and block only")
    for attr, allowed in (("mode", ("ci", "off")), ("effort_field", ("reasoning_effort", "output_config")), ("api", ("anthropic", "openai")), ("auth", ("x-api-key", "bearer"))):
        if getattr(cfg, attr) not in allowed:
            raise SystemExit(f"ai.yaml: {attr} must be one of {', '.join(allowed)}, not {getattr(cfg, attr)!r}")
    return cfg
