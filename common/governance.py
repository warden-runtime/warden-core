"""JSON Schema admission and validation shared by the engine and the tool gateway."""

import json
import logging
from typing import Any

import jsonschema

from common.utils import coerce_llm_json_from_schema

logger = logging.getLogger(__name__)


def validate_against_schema(data: Any, schema: dict[str, Any], label: str) -> None:
    """Validate data against JSON Schema; log and re-raise on failure.

    Args:
        data: Instance to validate (any JSON-serializable structure).
        schema: JSON Schema dict (Draft-7 compatible).
        label: Label for log messages (e.g. "Tool foo input").

    Raises:
        jsonschema.ValidationError: If data does not conform to schema.
    """
    try:
        jsonschema.validate(instance=data, schema=schema)
    except jsonschema.ValidationError as e:
        logger.exception("%s validation failed: %s", label, e)
        raise


def admit_and_validate(
    data: dict[str, Any],
    schema: dict[str, Any],
    label: str,
) -> dict[str, Any]:
    """Admit LLM-authored JSON against *schema*, then strict-validate.

    Best-effort coercion of present fields (stringified arrays/objects, scalar
    strings) then :func:`validate_against_schema`. Returns the admitted dict for
    durable saga / tool use. Does not invent missing keys.
    """
    admitted = coerce_llm_json_from_schema(data, schema)
    validate_against_schema(admitted, schema, label)
    return admitted


def validate_tool_output(
    raw_output: str,
    output_schema: dict[str, Any],
    tool_name: str,
) -> None:
    """Validate tool output text against a JSON Schema (JSON body or wrapped plain text)."""
    label = f"Tool {tool_name} output"
    try:
        parsed = json.loads(raw_output)
        validate_against_schema(parsed, output_schema, label)
    except json.JSONDecodeError:
        validate_against_schema({"text": raw_output}, output_schema, label)
