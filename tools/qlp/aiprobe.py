"""Measure how the provider reacts to reasoning controls: one fixed assessment batch, several request variants."""

from __future__ import annotations

import json
import time

from . import log
from .ai import harness, providers
from .ai.config import AIConfig
from .ai.tasks import Task, parse_reply, render
from .layout import REPO_ROOT

STATE = REPO_ROOT / ".cache" / "ai"  # same state as the tracker, so probe calls count in the shared window

SAMPLE = [
    {"sha": "1" * 40, "subject": "drm/msm/dp: fix HPD state machine after resume", "paths": ["drivers/gpu/drm/msm/dp/dp_display.c"],
     "evidence": "built: drivers/gpu/drm/msm/dp/dp_display.o", "message": "The HPD state is not reset on resume, so the link stays down.",
     "diff": "-\tdp->hpd_state = ST_CONNECTED;\n+\tdp->hpd_state = ST_DISCONNECTED;"},
    {"sha": "2" * 40, "subject": "arm64: dts: qcom: qcs6490-radxa-dragon-q6a: enable UFS gear 4", "paths": ["arch/arm64/boot/dts/qcom/qcs6490-radxa-dragon-q6a.dts"],
     "evidence": "board device tree", "message": "Allow HS-G4 on boards with a capable module.",
     "diff": "-\tlimit-gear-rate = \"rate-a\";\n+\tlimit-gear-rate = \"rate-b\";"},
    {"sha": "3" * 40, "subject": "media: iris: add support for SM8650", "paths": ["drivers/media/platform/qcom/iris/iris_platform_sm8650.c"],
     "evidence": "built: drivers/media/platform/qcom/iris/", "message": "Add the platform data for SM8650.",
     "diff": "+static const struct iris_platform_data sm8650_data = {\n+\t.firmware_name = \"qcom/vpu/vpu33_p4.mbn\","},
    {"sha": "4" * 40, "subject": "net: stmmac: fix a typo in a comment", "paths": ["drivers/net/ethernet/stmicro/stmmac/stmmac_main.c"],
     "evidence": "not built: CONFIG_STMMAC_ETH is off", "message": "Fix a typo.", "diff": "-/* recieve */\n+/* receive */"},
    {"sha": "5" * 40, "subject": "r8169: add RTL8111K chip version", "paths": ["drivers/net/ethernet/realtek/r8169_main.c"],
     "evidence": "built: drivers/net/ethernet/realtek/r8169_main.o", "message": "Recognise the RTL8111K by its XID.",
     "diff": "+\t{ 0x7cf, 0x6c0, RTL_GIGA_MAC_VER_46 },"},
]
PROFILE = "Radxa Dragon Q6A: RTL8111H/K 1 GbE on PCIe0 (r8169), RA620 DP-to-HDMI bridge, UFS 3.1 module, Venus/Iris VPU on SC7280."

VARIANTS = [
    ("anthropic, output_config effort low", "anthropic", {"output_config": {"effort": "low"}}),
    ("anthropic, output_config effort high", "anthropic", {"output_config": {"effort": "high"}}),
    ("anthropic, output_config effort max", "anthropic", {"output_config": {"effort": "max"}}),
]
OPENAI_CODING = "https://api.z.ai/api/coding/paas/v4"


def _budget(cfg: AIConfig) -> harness.Budget:
    return harness.Budget(cfg, harness.usage_log(STATE, "probe"))


def _metered(cfg: AIConfig, budget: harness.Budget, task_id: str, fn):
    """Run one agent call with the budget, recording every turn it sent even when it raises."""
    meter: dict = {"calls": 0, "usage": {}}
    try:
        return fn(meter)
    finally:
        budget.record_calls(task_id, "probe", cfg.model_for("review"), meter["calls"], meter["usage"])


def run(cfg: AIConfig) -> list[dict]:
    task = Task("T6", "probe", prompt_version=cfg.prompt_version, meta={"shas": [c["sha"] for c in SAMPLE]},
                fields={"FAMILY": "qcs6490", "BASE": "v7.3.1", "PROFILE": PROFILE, "COMMITS_JSON": json.dumps(SAMPLE, indent=1)})
    prompt = render(task)
    model = cfg.model_for("triage")
    budget = _budget(cfg)
    rows = []
    for label, api, extra in VARIANTS:
        start = time.monotonic()
        row = {"variant": label, "status": "", "output": 0, "reasoning": "", "seconds": 0, "items": 0}
        stop = budget.allow()
        if stop:
            row["status"] = f"deferred: {stop}"
            rows.append(row)
            continue
        try:
            if api == "anthropic":
                auth = {"authorization": f"Bearer {cfg.api_key}"} if cfg.auth == "bearer" else {"x-api-key": cfg.api_key}
                body = {"model": model, "max_tokens": 16000, "system": [{"type": "text", "text": prompt.system}],
                        "messages": [{"role": "user", "content": prompt.user}], **extra}
                data = providers._post(f"{cfg.base_url.rstrip('/')}/v1/messages",
                                       {**auth, "anthropic-version": "2023-06-01"}, body, cfg.timeout_s)
                budget.record_calls("probe-effort", "probe", model, 1, providers._usage("anthropic", data.get("usage") or {}))
                text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
                usage = data.get("usage") or {}
                row["output"] = usage.get("output_tokens", 0)
                row["status"] = data.get("stop_reason", "")
            else:
                body = {"model": model, "max_tokens": 16000,
                        "messages": [{"role": "system", "content": prompt.system}, {"role": "user", "content": prompt.user}], **extra}
                data = providers._post(f"{OPENAI_CODING}/chat/completions", {"authorization": f"Bearer {cfg.api_key}"}, body, cfg.timeout_s)
                budget.record_calls("probe-effort", "probe", model, 1, providers._usage("openai", data.get("usage") or {}))
                choice = (data.get("choices") or [{}])[0]
                text = (choice.get("message") or {}).get("content") or ""
                usage = data.get("usage") or {}
                row["output"] = usage.get("completion_tokens", 0)
                row["reasoning"] = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", "")
                row["status"] = choice.get("finish_reason", "")
            parsed, errors = parse_reply(task, text)
            row["items"] = len(parsed["items"]) if parsed else 0
            for item in (parsed or {}).get("items", []):
                log.info(f"  {label}: {item['sha'][:4]} {item['decision']:<5} {item['confidence']:<6} {item['reason'][:110]}")
            if errors:
                row["status"] += f" ({errors[0][:50]})"
        except providers.ProviderError as e:
            row["status"] = str(e)[:90]
        row["seconds"] = round(time.monotonic() - start)
        log.info(f"{label}: {row['status']}, {row['output']} output tokens, {row['seconds']} s, {row['items']} items")
        rows.append(row)
    return rows


def run_tools(cfg: AIConfig, work) -> dict:
    """One multi-turn call with the review tools on this repository, to check that the endpoint handles tool use."""
    from .ai import agent

    box = agent.Toolbox(work)
    system = ("You answer questions about a source tree. Use the tools to find the code, never guess. "
              "Reply with one JSON object only: {\"answer\": string, \"where\": \"file:line\"}.")
    prompt = "What message does Budget.allow return when the run budget of calls is used up, and where is it?"
    start = time.monotonic()
    row = {"status": "", "turns": 0, "output": 0, "seconds": 0, "lookups": [], "answer": ""}
    try:
        budget = _budget(cfg)
        reply = _metered(cfg, budget, "probe-tools", lambda meter: agent.complete(
            cfg, system, prompt, tools=box, max_turns=6, allow=budget.allow, max_tokens=8000, model=cfg.model_for("review"),
            effort="high", meter=meter))
        row.update(status="cut at limit" if reply.truncated else "ok", turns=reply.calls, output=reply.usage.get("output", 0),
                   lookups=reply.tool_log, answer=reply.text.strip()[:300])
    except providers.ProviderError as e:
        row["status"] = str(e)[:200]
    row["seconds"] = round(time.monotonic() - start)
    return row


def run_mcp(cfg: AIConfig, work) -> int:
    """List the MCP tools with their schemas, try each once, then one agent call that needs the web."""
    from .ai import agent, mcp

    ok = True
    for label, url in (("web search", cfg.mcp_web_search), ("web reader", cfg.mcp_web_reader)):
        try:
            server = mcp.Server(url, cfg.api_key)
            tools = server.connect()
            for name, spec in tools.items():
                log.info(f"{label}: tool {name} schema {json.dumps(spec.get('inputSchema'))[:400]}")
        except mcp.MCPError as e:
            log.error(f"{label}: {e}")
            ok = False
    cfg.web_tools = True
    web = agent.web_tools(cfg)
    log.info(f"web tools ready: {', '.join(web) or 'none'}")
    box = agent.Toolbox(work, web=web, web_limit=6)
    system = ("You answer questions about Linux kernel patches. Use the tools, never guess. "
              "Reply with one JSON object only: {\"answer\": string, \"sources\": [string]}.")
    prompt = ("ROCKNIX carries kernel patches for the SM8750 (Snapdragon 8 Elite) handhelds. Find where they keep them "
              "and name two patches that touch the display. Use web_search, then web_read if needed.")
    start = time.monotonic()
    try:
        budget = _budget(cfg)
        reply = _metered(cfg, budget, "probe-mcp", lambda meter: agent.complete(
            cfg, system, prompt, tools=box, max_turns=6, allow=budget.allow, max_tokens=8000, model=cfg.model_for("review"),
            effort="high", meter=meter))
        log.info(f"agent: {reply.calls} turns, {reply.usage.get('output', 0)} output tokens, {round(time.monotonic() - start)} s")
        log.info(f"lookups: {', '.join(reply.tool_log) or 'none'}")
        log.info(f"answer: {reply.text.strip()[:600]}")
        ok = ok and any(l.startswith("web_") for l in reply.tool_log)
    except providers.ProviderError as e:
        log.error(f"agent: {e}")
        ok = False
    return 0 if ok else 1
