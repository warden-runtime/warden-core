"""Admit tool-call arguments against the tool's own MCP ``inputSchema``."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from common.agent_adapter import ExecutionStepError
from common.compensation_context import WARDEN_TOOL_IDEMPOTENCY_KEY
from common.error_details import build_step_error_details
from common.tool_arg_bind import overlay_bound_tool_arguments
from common.utils import coerce_llm_json_from_schema, omit_disallowed_nulls
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, best_match
from jsonschema.validators import validator_for
from referencing import Registry

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from jsonschema.exceptions import ValidationError

logger = logging.getLogger(__name__)

# Schema keywords that can admit arguments not listed under ``properties``.
_OPEN_SHAPE_KEYWORDS = (
    "$ref",
    "allOf",
    "anyOf",
    "dependentSchemas",
    "if",
    "oneOf",
    "patternProperties",
)
# Root-level failures whose jsonschema message names arguments without echoing their values.
_VALUE_FREE_ROOT_VALIDATORS = frozenset({"additionalProperties", "dependentRequired"})


class ToolArgumentsRejected(ExecutionStepError):
    """The caller's arguments do not satisfy the tool's schema; the tool was not called.

    An agent can read the message, correct the arguments, and call again. A commit step
    has nobody to correct them, so there it fails the step.
    """

    def __init__(self, *, tool: str, reason: str) -> None:
        message = f"Invalid arguments for tool {tool!r}: {reason}"
        super().__init__(
            message,
            tool=tool,
            error_details=build_step_error_details(
                code="TOOL_ARGUMENTS_INVALID", message=message, tool=tool
            ),
        )


@dataclass(frozen=True)
class ArgumentProblem:
    """Why arguments fail the schema, and whether the caller could have caused it."""

    reason: str
    caller_can_fix: bool = True


def as_object_schema(input_schema: dict[str, Any] | None) -> dict[str, Any]:
    """MCP servers may omit ``type``/``properties`` on tools without arguments."""
    return {"type": "object", **(input_schema or {})}


def agent_facing_schema(input_schema: dict[str, Any], hidden: Collection[str]) -> dict[str, Any]:
    """The tool's schema minus arguments the agent does not control."""
    schema = dict(input_schema)
    properties = schema.get("properties")
    if isinstance(properties, dict):
        schema["properties"] = {k: v for k, v in properties.items() if k not in hidden}
    required = schema.get("required")
    if isinstance(required, list):
        schema["required"] = [name for name in required if name not in hidden]
    return schema


def check_tool_schema(tool: str, input_schema: dict[str, Any]) -> None:
    """Refuse a tool whose schema cannot be enforced."""
    validator = validator_for(input_schema, default=Draft202012Validator)
    try:
        validator.check_schema(input_schema)
    except SchemaError as exc:
        raise _schema_unusable(tool, exc.message) from exc


def admit_model_arguments(
    arguments: dict[str, Any],
    *,
    tool: str,
    input_schema: dict[str, Any],
    bound: dict[str, Any],
) -> tuple[dict[str, Any], ArgumentProblem | None]:
    """Repair common LLM JSON mistakes, pin bound values, and check the result."""
    # Never let a model choose the key that downstream systems deduplicate on.
    authored = {k: v for k, v in arguments.items() if k != WARDEN_TOOL_IDEMPOTENCY_KEY}
    hidden = {*bound, WARDEN_TOOL_IDEMPOTENCY_KEY}

    def _pin(values: dict[str, Any]) -> dict[str, Any]:
        pinned = overlay_bound_tool_arguments(values, bound, input_schema)
        return omit_disallowed_nulls(pinned, input_schema)

    coerced = _pin(coerce_llm_json_from_schema(authored, input_schema))
    problem = find_argument_problem(coerced, tool=tool, input_schema=input_schema, hidden=hidden)
    if problem is None:
        return coerced, None
    # Coercion only understands simple schemas; do not let it break a valid call.
    literal = _pin(authored)
    if find_argument_problem(literal, tool=tool, input_schema=input_schema, hidden=hidden) is None:
        return literal, None
    return coerced, problem


def admit_exact_arguments(
    arguments: dict[str, Any],
    *,
    tool: str,
    input_schema: dict[str, Any],
) -> tuple[dict[str, Any], ArgumentProblem | None]:
    """Check saga-resolved arguments as they are: policy and reviewers approved these values.

    Unresolved optional bindings arrive as null and are dropped where null is not allowed.
    """
    admitted = omit_disallowed_nulls(arguments, input_schema)
    return admitted, find_argument_problem(admitted, tool=tool, input_schema=input_schema)


def find_argument_problem(
    arguments: dict[str, Any],
    *,
    tool: str,
    input_schema: dict[str, Any],
    hidden: Collection[str] = (),
) -> ArgumentProblem | None:
    undeclared = _undeclared_arguments(arguments, input_schema)
    if undeclared:
        return ArgumentProblem(f"unknown argument(s): {', '.join(undeclared)}")
    validator_cls = validator_for(input_schema, default=Draft202012Validator)
    # An empty registry keeps server-supplied ``$ref`` URLs from being fetched.
    validator = validator_cls(input_schema, registry=Registry())
    try:
        errors = list(validator.iter_errors(arguments))
    except Exception as exc:
        # Unresolvable $ref, or a pattern that Python's regex engine cannot compile.
        raise _schema_unusable(tool, str(exc)) from exc
    return _describe_errors(errors, arguments=arguments, hidden=hidden) if errors else None


def _undeclared_arguments(arguments: dict[str, Any], input_schema: dict[str, Any]) -> list[str]:
    """Arguments the tool never mentions.

    JSON Schema allows these by default, but servers ignore them, so a typo or a dropped
    argument would go unnoticed. ``additionalProperties: true`` (or a schema) opts in.
    """
    properties = input_schema.get("properties")
    if not isinstance(properties, dict):
        return []
    if input_schema.get("additionalProperties") not in (None, False):
        return []
    if any(keyword in input_schema for keyword in _OPEN_SHAPE_KEYWORDS):
        return []
    return sorted(set(arguments) - set(properties))


def _describe_errors(
    errors: Iterable[ValidationError],
    *,
    arguments: dict[str, Any],
    hidden: Collection[str],
) -> ArgumentProblem:
    errors = list(errors)
    for error in errors:
        names = _hidden_arguments_at_fault(error, arguments=arguments, hidden=hidden)
        if names:
            return ArgumentProblem(
                f"value supplied by the saga for {', '.join(names)} is missing or invalid "
                f"({error.validator})",
                caller_can_fix=False,
            )
    error = best_match(errors) or errors[0]
    path = ".".join(str(part) for part in error.absolute_path)
    if path:
        return ArgumentProblem(f"{path}: {error.message}")
    if error.validator == "required":
        return ArgumentProblem(
            f"missing required argument(s): {', '.join(_missing_arguments(error, arguments))}"
        )
    if error.validator in _VALUE_FREE_ROOT_VALIDATORS:
        return ArgumentProblem(error.message)
    # jsonschema quotes the whole instance here, which would show the agent hidden values.
    return ArgumentProblem(f"arguments do not satisfy the schema's {error.validator!r} rule")


def _missing_arguments(error: ValidationError, arguments: dict[str, Any]) -> list[str]:
    required = error.validator_value if isinstance(error.validator_value, list) else []
    return [str(name) for name in required if name not in arguments]


def _hidden_arguments_at_fault(
    error: ValidationError,
    *,
    arguments: dict[str, Any],
    hidden: Collection[str],
) -> list[str]:
    if error.absolute_path:
        name = str(error.absolute_path[0])
        return [name] if name in hidden else []
    if error.validator == "required":
        return [name for name in _missing_arguments(error, arguments) if name in hidden]
    return []


def _schema_unusable(tool: str, reason: str) -> ExecutionStepError:
    message = f"MCP tool {tool!r} publishes an input schema that cannot be enforced: {reason}"
    logger.error(message)
    return ExecutionStepError(
        message,
        tool=tool,
        error_details=build_step_error_details(
            code="TOOL_SCHEMA_INVALID", message=message, tool=tool
        ),
    )
