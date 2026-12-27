"""Fit a step's ``output_schema`` to what providers accept for structured output.

Providers compile the schema into a grammar and support only part of JSON Schema: every
object must be closed, and value limits (``minLength``, ``pattern``, ...) are refused or
ignored. Limits move into the description as a hint. Warden validates the answer against
the author's schema afterwards, so nothing is enforced less strictly.
"""

from __future__ import annotations

import json
from typing import Any

_KEPT = frozenset({"type", "description", "title", "enum", "const"})
_STRUCTURE = frozenset({"properties", "required", "items", "additionalProperties"})
_ANNOTATIONS = frozenset({"$schema", "$id", "$comment", "default", "examples"})
_LIMITS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
        "format",
        "minItems",
        "maxItems",
        "uniqueItems",
    }
)


class _NotExpressible(Exception):
    """The schema means something a provider grammar cannot say."""


def closed_schema(schema: dict[str, Any], *, require_all: bool) -> dict[str, Any] | None:
    """Return the provider form of ``schema``, or None when it cannot be expressed.

    With ``require_all``, optional properties become required and nullable; undo that on
    the answer with :func:`drop_absent_nulls`.
    """
    try:
        closed = _close(schema, require_all=require_all)
    except _NotExpressible:
        return None
    return closed if closed.get("type") == "object" else None


def drop_absent_nulls(value: Any, schema: Any) -> Any:
    """Remove nulls standing in for optional properties the author did not make nullable."""
    if not isinstance(schema, dict):
        return value
    if isinstance(value, list):
        return [drop_absent_nulls(entry, schema.get("items")) for entry in value]
    if not isinstance(value, dict):
        return value
    properties = schema.get("properties") or {}
    return {
        name: drop_absent_nulls(entry, properties.get(name))
        for name, entry in value.items()
        if entry is not None or _null_is_meant(name, schema)
    }


def _null_is_meant(name: str, schema: dict[str, Any]) -> bool:
    if name in (schema.get("required") or []):
        return True
    return _allows_null((schema.get("properties") or {}).get(name))


def _types(schema: dict[str, Any]) -> list[Any]:
    declared = schema.get("type")
    return declared if isinstance(declared, list) else [declared]


def _allows_null(schema: Any) -> bool:
    if not isinstance(schema, dict):
        return True
    if "enum" in schema:
        return None in schema["enum"]
    if "const" in schema:
        return schema["const"] is None
    return "type" not in schema or "null" in _types(schema)


def _close(schema: Any, *, require_all: bool) -> dict[str, Any]:
    if not isinstance(schema, dict):
        raise _NotExpressible
    if schema.keys() - _KEPT - _STRUCTURE - _ANNOTATIONS - _LIMITS:
        raise _NotExpressible
    if not schema.keys() & {"type", "enum", "const"}:
        raise _NotExpressible
    out = {key: value for key, value in schema.items() if key in _KEPT}
    _describe_limits(out, schema)
    if "object" in _types(schema):
        out.update(_closed_object(schema, require_all=require_all))
    if "array" in _types(schema):
        out["items"] = _close(schema.get("items"), require_all=require_all)
    return out


def _describe_limits(out: dict[str, Any], schema: dict[str, Any]) -> None:
    limits = [
        f"{key}: {json.dumps(schema[key], ensure_ascii=False)}" for key in schema if key in _LIMITS
    ]
    if limits:
        described = [out["description"]] if out.get("description") else []
        out["description"] = " ".join([*described, f"({', '.join(limits)})"])


def _closed_object(schema: dict[str, Any], *, require_all: bool) -> dict[str, Any]:
    properties = schema.get("properties")
    required = schema.get("required") or []
    # An author who says extra keys are welcome wants them; closing the object would forbid them.
    if not properties or schema.get("additionalProperties", False) is not False:
        raise _NotExpressible
    if not set(required) <= properties.keys():
        raise _NotExpressible
    closed = {name: _close(spec, require_all=require_all) for name, spec in properties.items()}
    if require_all:
        for name in properties.keys() - set(required):
            closed[name] = _nullable(closed[name])
        required = list(properties)
    return {"properties": closed, "required": list(required), "additionalProperties": False}


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    if _allows_null(schema):
        return schema
    if "const" in schema:
        return {"anyOf": [schema, {"type": "null"}]}
    out = dict(schema)
    if "type" in out:
        out["type"] = [*(t for t in _types(out) if t != "null"), "null"]
    if "enum" in out:
        out["enum"] = [*out["enum"], None]
    return out
