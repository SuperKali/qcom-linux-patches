"""Small JSON Schema subset validator for model replies (no extra dependency)."""

from __future__ import annotations

import json
from pathlib import Path

SCHEMAS = Path(__file__).parent / "schemas"
_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool}


def load(name: str) -> dict:
    return json.loads((SCHEMAS / f"{name}.json").read_text())


def clip(value, schema: dict):
    """Fit a reply to the schema limits before validation, so one long field does not cost the whole reply.
    Strings over maxLength are cut ("..." when marked clip), arrays over maxItems are cut, keys the schema
    forbids are dropped. Type, enum and required violations are left for validate."""
    t = schema.get("type")
    if t == "string" and isinstance(value, str) and len(value) > schema.get("maxLength", len(value)):
        n = schema["maxLength"]
        return value[:n - 3].rstrip() + "..." if schema.get("clip") and n > 3 else value[:n]
    if t == "array" and isinstance(value, list):
        return [clip(v, schema.get("items", {})) for v in value[:schema.get("maxItems", len(value))]]
    if t == "object" and isinstance(value, dict):
        props = schema.get("properties", {})
        strict = schema.get("additionalProperties") is False
        return {k: clip(v, props[k]) if k in props else v for k, v in value.items() if k in props or not strict}
    return value


def validate(value, schema: dict, path: str = "$") -> list[str]:
    """Return a list of errors, empty when value matches schema."""
    errors: list[str] = []
    t = schema.get("type")
    if t and not isinstance(value, _TYPES[t]) or (t in ("integer", "number") and isinstance(value, bool)):
        return [f"{path}: expected {t}"]
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in {schema['enum']}")
    if t == "string" and len(value) > schema.get("maxLength", float("inf")):
        errors.append(f"{path}: longer than {schema['maxLength']}")
    if t == "array":
        if len(value) > schema.get("maxItems", float("inf")):
            errors.append(f"{path}: more than {schema['maxItems']} items")
        for i, item in enumerate(value):
            errors += validate(item, schema.get("items", {}), f"{path}[{i}]")
    if t == "object":
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing {key}")
        for key, item in value.items():
            if key in props:
                errors += validate(item, props[key], f"{path}.{key}")
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected key {key}")
    return errors
