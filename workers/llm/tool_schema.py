"""Shape tool definitions the way provider function-calling APIs accept them."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from common.llm import ToolDefinition

# Providers reject these at the root of a tool schema. The gateway still enforces them.
_UNSUPPORTED_AT_ROOT = frozenset({"allOf", "anyOf", "enum", "not", "oneOf"})
# Values under these keywords are data, not schemas.
_DATA_KEYWORDS = frozenset({"const", "default", "enum", "examples"})


def _is_array_schema(schema: dict[str, Any]) -> bool:
    declared = schema.get("type")
    return declared == "array" or (isinstance(declared, list) and "array" in declared)


def _with_array_items(schema: Any) -> Any:
    """OpenAI rejects array schemas without ``items``; MCP servers often omit it."""
    if isinstance(schema, list):
        return [_with_array_items(entry) for entry in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: v if k in _DATA_KEYWORDS else _with_array_items(v) for k, v in schema.items()}
    if _is_array_schema(out):
        out.setdefault("items", {})
    return out


def provider_parameters(tool: ToolDefinition) -> dict[str, Any]:
    """The tool's JSON Schema, keeping descriptions, enums, and nested types."""
    root = {k: v for k, v in tool.input_schema.items() if k not in _UNSUPPORTED_AT_ROOT}
    root["type"] = "object"
    # Argument names may collide with keywords ("default", "enum"), so map over them directly.
    properties = root.pop("properties", None) or {}
    schema = _with_array_items(root)
    schema["properties"] = {name: _with_array_items(spec) for name, spec in properties.items()}
    return schema


def openai_tool(tool: ToolDefinition) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": provider_parameters(tool),
        },
    }


def anthropic_tool(tool: ToolDefinition) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "input_schema": provider_parameters(tool),
    }
