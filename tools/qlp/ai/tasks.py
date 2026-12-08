"""Build token-lean prompts for the AI tasks and parse their replies.

The system message is static per task type (rules, conflict format, schema), so providers can cache it.
Everything that changes per call, nonce included, goes into the user message.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from . import schema

PROMPTS = Path(__file__).parent / "prompts"
SPLIT = "=== INPUTS ==="
PLACEHOLDER = re.compile(r"{{([A-Z_]+)}}")
TRUSTED_FIELDS = {"NONCE", "CONFLICTS"}

# task type -> (prompt stem, schema name)
TASKS = {
    "T1": ("t1", "resolve"),   # cherry-pick conflict
    "T2": ("t2", "resolve"),   # overlay three-way merge
    "T3": ("t3", "resolve"),   # base bump conflict
    "T4": ("t4", "summary"),   # PR summary lines
    "T5": ("t5", "diagnose"),  # compile failure explanation
    "T6": ("t6", "triage"),    # relevance assessment of candidate commits
    "T7": ("t7", "review"),    # review of the backports in a pull request
    "T8": ("t8", "compare"),   # why our copy of a followed file differs from upstream
}
RESOLVE = {"T1", "T2", "T3"}


@dataclass
class Task:
    type: str
    id: str
    fields: dict[str, str] = field(default_factory=dict)   # prompt placeholders
    files: dict[str, str] = field(default_factory=dict)    # conflicted path -> content with zdiff3 markers
    allowed_write: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)               # data for checks, never sent (e.g. expected shas)
    prompt_version: str = "v2"
    context_lines: int = 20

    @property
    def schema_name(self) -> str:
        return TASKS[self.type][1]

    def cache_key(self, model: str, tools: bool = False) -> str:
        """Same key only for the same inputs, prompts, schema and lookup mode. meta["key_fields"] replaces the
        fields in the key when a field holds something that changes without changing the question (a URL)."""
        h = hashlib.sha256()
        fields = self.meta.get("key_fields", self.fields)
        for part in (self.type, model, self.prompt_version, prompt_hash(self.type, self.prompt_version), "tools" if tools else "",
                     json.dumps(fields, sort_keys=True), json.dumps(self.files, sort_keys=True)):
            h.update(part.encode())
            h.update(b"\0")
        return h.hexdigest()


@dataclass
class Prompt:
    system: str
    user: str
    nonce: str

    @property
    def est_tokens(self) -> int:
        return (len(self.system) + len(self.user)) // 4


def _read(name: str, version: str) -> str:
    return (PROMPTS / f"{name}.{version}.md").read_text()


def prompt_hash(task_type: str, version: str = "v2") -> str:
    """Hash of everything static the model sees for a task: system prompt, task template and schema."""
    stem, schema_name = TASKS[task_type]
    h = hashlib.sha256()
    for part in (system_prompt(task_type, version), _read(stem, version), json.dumps(schema.load(schema_name), sort_keys=True)):
        h.update(part.encode())
        h.update(b"\0")
    return h.hexdigest()[:16]


def excerpts(files: dict[str, str], context: int, nonce: str) -> str:
    """One data block per conflict region with `context` lines around it. Markers get a hunk number."""
    blocks = []
    for path, content in files.items():
        lines = content.splitlines(keepends=True)
        spans, start, n = [], None, 0
        for i, line in enumerate(lines):
            if line.startswith("<<<<<<<"):
                start, n = i, n + 1
                lines[i] = f"<<<<<<< ours #{n}\n"
            elif line.startswith(">>>>>>>") and start is not None:
                spans.append((max(0, start - context), min(len(lines), i + 1 + context)))
                start = None
        merged: list[list[int]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        for a, b in merged:
            body = "".join(lines[a:b]).rstrip("\n")
            blocks.append(f'<data-{nonce} name="conflict:{path}" lines="{a + 1}-{b}">\n{body}\n</data-{nonce}>')
    return "\n\n".join(blocks)


def trim_patch(patch: str, keep_paths: list[str] | None) -> str:
    """Drop diffstat, index lines, signature and the diffs of files that are not in conflict."""
    out, skipped, keep, in_stat = [], [], True, False
    for line in patch.splitlines():
        if line == "---" and not out[-1:] == ["---"]:
            in_stat = True
            out.append(line)
            continue
        if line.startswith("diff --git "):
            in_stat = False
            path = line.split(" b/", 1)[-1]
            keep = keep_paths is None or path in keep_paths
            if not keep:
                skipped.append(path)
        if in_stat or line.startswith("index ") or not keep:
            continue
        if line == "-- ":
            break
        out.append(line)
    if skipped:
        out.append(f"(diffs of {len(skipped)} other files omitted: {', '.join(skipped[:12])}{' ...' if len(skipped) > 12 else ''})")
    return "\n".join(out)


def system_prompt(task_type: str, version: str = "v2") -> str:
    """Static part: identical for every call of the same task type."""
    stem, schema_name = TASKS[task_type]
    static = _read(stem, version).split(SPLIT)[0].rstrip()
    parts = [_read("system", version).rstrip()]
    if task_type in RESOLVE:
        parts.append(_read("conflicts", version).rstrip())
    parts.append(static.replace("{{SCHEMA}}", json.dumps(schema.load(schema_name), separators=(",", ":"))))
    text = "\n\n".join(parts) + "\n"
    if PLACEHOLDER.search(text):
        raise ValueError(f"{task_type}: placeholder left in the static prompt")
    return text


def render(task: Task) -> Prompt:
    stem, _ = TASKS[task.type]
    nonce = secrets.token_hex(6)
    fields = dict(task.fields)
    if task.type in RESOLVE and "UPSTREAM_PATCH" in fields:
        fields["UPSTREAM_PATCH"] = trim_patch(fields["UPSTREAM_PATCH"], list(task.files) or None)
    for key, value in fields.items():
        if f"data-{nonce}" in value:
            raise ValueError(f"{key} contains the nonce, refusing to build the prompt")
    values = {**fields, "NONCE": nonce, "CONFLICTS": excerpts(task.files, task.context_lines, nonce)}
    inputs = _read(stem, task.prompt_version).split(SPLIT, 1)[1].lstrip("\n")
    missing = sorted(set(PLACEHOLDER.findall(inputs)) - set(values))
    if missing:
        raise KeyError(f"{task.type}: missing prompt fields {', '.join(missing)}")
    user = PLACEHOLDER.sub(lambda m: values[m.group(1)], inputs).rstrip() + "\n"
    return Prompt(system=system_prompt(task.type, task.prompt_version), user=user, nonce=nonce)


HEX = re.compile(r"\b[0-9a-f]{7,40}\b")


def _clean_shas(value):
    """Keep only the hex id when the model decorates a sha, for example "abc123def456 (subject)".
    depends_on keeps only entries holding a sha of 7+ hex chars: an empty prefix would match every commit."""
    if isinstance(value, list):
        return [_clean_shas(v) for v in value]
    if isinstance(value, dict):
        out = {k: _clean_shas(v) for k, v in value.items()}
        if isinstance(out.get("sha"), str) and len(out["sha"]) > 40:
            m = HEX.search(out["sha"].lower())
            if m:
                out["sha"] = m.group(0)
        if isinstance(out.get("depends_on"), list):
            out["depends_on"] = clean_depends(out["depends_on"])
        return out
    return value


def clean_depends(items: list) -> list[str]:
    out = []
    for d in items:
        m = HEX.search(str(d).strip().lower()) if isinstance(d, str) else None
        if m and m.group(0) not in out:
            out.append(m.group(0))
    return out


def parse_reply(task: Task, text: str) -> tuple[dict | None, list[str]]:
    """Extract and validate the JSON object. Returns (data, errors)."""
    body = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", body, re.S)
    if fence:
        body = fence.group(1)
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end < start:
        return None, ["reply contains no JSON object"]
    try:
        data = json.loads(body[start:end + 1])
    except json.JSONDecodeError as e:
        return None, [f"reply is not valid JSON: {e}"]
    spec = schema.load(task.schema_name)
    data = schema.clip(_clean_shas(data), spec)
    errors = schema.validate(data, spec)
    return (data if not errors else None), errors
