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
    max_calls_per_run: int = 0          # 0: no limit, the provider quota answer defers the rest to the next run
    max_calls_per_window: int = 0       # calls in the rolling provider window, 0: no own count
    window_hours: int = 5               # Z.ai Coding Plan quota resets every 5 hours
    quota_url: str = ""                 # provider quota API, empty: derived from base_url for Z.ai, none elsewhere
    quota_stop_at: int = 95             # stop at this share of the provider's window, the rest runs after the reset
    run_hours: float = 0                # stop asking after this many hours of a run, 0 for no limit
    review_tools: bool = True           # the AI may run read-only shell commands on the runner and search upstream
    max_tool_turns: int = 0             # lookup turns one task may spend, 0: until it answers or task_minutes pass
    max_tools_per_turn: int = 0         # lookups one turn may run, 0: no limit
    task_minutes: int = 30              # wall clock one task may investigate before it must answer, 0: no limit
    context_tokens: int = 1000000       # context window of the model
    compact_at: float = 0.8             # share of the window at which a long investigation is compacted into notes
    compare_max_calls: int = 0          # provider calls the file comparisons (T8) may spend in one run, 0: no limit
    compare_tool_turns: int = 0         # lookup turns one comparison may spend, 0: no limit
    web_tools: bool = False             # web search through the provider's MCP server
    web_read: str = "local"             # local: pages fetched on the runner, Jina for PDFs and script pages | zai | off
    web_calls_per_run: int = 0          # hard cap per run, 0: only the share of the monthly quota
    web_stop_at: int = 95               # share of the monthly web calls runs may spend, the rest stays for manual use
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
    summary_max_calls: int = 0          # T4 calls per run, 0: no limit
    bump_max_calls: int = 0             # conflict resolutions (T3) one bump may ask for, 0: no limit
    bump_review_max: int = 0            # refreshed or rebased patches of one bump that get an AI review, 0: all
    verify: bool = True                 # a second, independent pass tries to disprove every skip and every review note
    triage_batch: int = 10              # commits per assessment call on the first pass
    retry_days: int = 7                 # an answer that failed with the same inputs is asked again after this long
    memo_days: int = 60                 # memo entries no run read for this long are pruned
    prompt_version: str = "v3"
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
        run side by side, since parallel jobs cannot see each other's calls. 0 means no limit."""
        jobs = max(1, int(os.environ.get("QLP_JOBS", "1") or 1))
        caps = [c for c in (self.max_calls_per_run, max(1, self.max_calls_per_window // jobs) if self.max_calls_per_window else 0) if c]
        return min(caps) if caps else 0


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
    for attr, allowed in (("mode", ("ci", "off")), ("web_read", ("local", "zai", "off")), ("effort_field", ("reasoning_effort", "output_config")), ("api", ("anthropic", "openai")), ("auth", ("x-api-key", "bearer"))):
        if getattr(cfg, attr) not in allowed:
            raise SystemExit(f"ai.yaml: {attr} must be one of {', '.join(allowed)}, not {getattr(cfg, attr)!r}")
    return cfg
