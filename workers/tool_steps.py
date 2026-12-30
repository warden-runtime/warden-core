"""Commit and compensation steps: one deterministic tool call, no agent."""

from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING, Any

from common.agent_adapter import CompensationResult, ExecutionStepError, StepResult
from common.compensation_context import forward_tool_idempotency_key
from common.execution_timing import WorkerTimingAccumulator, elapsed_ms
from common.governance import validate_against_schema
from common.plugins.context import execution_scope_from_injection
from common.step_output import business_data_from_step_output, wrap_step_output_data
from workers.gateway import ToolGateway

if TYPE_CHECKING:
    from common.plugins.context import ExecutionScope
    from common.schemas.worker import WorkerBlueprint
    from workers.gateway import ToolResult

logger = logging.getLogger(__name__)


def _require_single_tool(tool_specs: list[dict[str, Any]], *, code: str) -> None:
    if len(tool_specs) != 1:
        raise ExecutionStepError(
            f"Step requires exactly one tool; got {len(tool_specs)}",
            error_details={"code": code, "got": len(tool_specs)},
        )


def _forward_key(scope: ExecutionScope | None) -> str | None:
    """Stable per step instance, so a redelivered or retried command reuses it."""
    if scope is None or not scope.trace_id or not scope.step_span_id:
        return None
    return forward_tool_idempotency_key(trace_id=scope.trace_id, span_id=scope.step_span_id)


def _with_saga_ids(details: dict[str, Any], scope: ExecutionScope | None) -> dict[str, Any]:
    if scope is None:
        return details
    return {
        **details,
        "idempotency_key": scope.idempotency_key,
        "saga_trace_id": scope.trace_id,
        "step_span_id": scope.step_span_id,
    }


def _json_object(result: ToolResult) -> dict[str, Any]:
    try:
        parsed = json.loads(result.text)
    except json.JSONDecodeError:
        parsed = None
    if not isinstance(parsed, dict):
        raise ExecutionStepError(
            "Commit tool must return a JSON object for output.data",
            tool=result.tool,
            error_details={"code": "commit_output_not_object", "tool": result.tool},
        )
    return parsed


async def _call_only_tool(
    gateway: ToolGateway,
    arguments: dict[str, Any],
    *,
    idempotency_key: str | None,
    scope: ExecutionScope | None,
) -> ToolResult:
    if len(gateway.tools) != 1:
        raise ExecutionStepError(
            "Commit step could not load exactly one MCP tool",
            error_details={
                "code": "commit_tool_load",
                "loaded": [gateway.tool_id(tool.name) for tool in gateway.tools],
            },
        )
    name = gateway.tools[0].name
    tool = gateway.tool_id(name)
    try:
        result = await gateway.call_exact(name, arguments, idempotency_key=idempotency_key)
    except ExecutionStepError as exc:
        details = _with_saga_ids(exc.error_details, scope)
        raise ExecutionStepError(str(exc), tool=tool, error_details=details) from exc
    except Exception as exc:
        details = _with_saga_ids({"error": str(exc), "tool": tool}, scope)
        raise ExecutionStepError(str(exc), tool=tool, error_details=details) from exc
    if result.is_error:
        details = {"code": "TOOL_OUTPUT_ERROR", "error": result.text, "tool": tool}
        raise ExecutionStepError(
            result.text, tool=tool, error_details=_with_saga_ids(details, scope)
        )
    return result


async def run_commit_step(
    *,
    worker_definition: WorkerBlueprint,
    arguments: dict[str, Any],
    tool_specs: list[dict[str, Any]],
    context: dict[str, Any] | None = None,
    output_schema: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> StepResult:
    """Call the step's only tool with the saga's resolved arguments.

    ``idempotency_key`` defaults to the stable forward key of the step instance.
    """
    _require_single_tool(tool_specs, code="commit_tool_count")
    ctx = context or {}
    scope = execution_scope_from_injection(ctx)
    raw_timing = ctx.get("timing")
    timing = raw_timing if isinstance(raw_timing, WorkerTimingAccumulator) else None
    if timing is not None:
        timing.start("commit_setup")
    async with ToolGateway.open(
        worker_definition=worker_definition, tool_specs=tool_specs, context=ctx
    ) as gateway:
        if timing is not None:
            timing.stop("commit_setup", bucket="setup_ms")
        started = time.perf_counter()
        result = await _call_only_tool(
            gateway,
            arguments,
            idempotency_key=idempotency_key or _forward_key(scope),
            scope=scope,
        )
        if timing is not None:
            timing.add_ms("tool_ms", elapsed_ms(started))

    data = _json_object(result)
    if output_schema:
        try:
            validate_against_schema(data, output_schema, "commit step output (data)")
        except Exception as exc:
            raise ExecutionStepError(
                str(exc), error_details={"error": str(exc), "validation": "output_schema"}
            ) from exc
    return StepResult(output=wrap_step_output_data(data))


async def run_compensation_step(
    *,
    worker_definition: WorkerBlueprint,
    arguments: dict[str, Any],
    tool_specs: list[dict[str, Any]],
    idempotency_key: str,
    context: dict[str, Any] | None = None,
) -> CompensationResult:
    """Call the undo tool once, keyed so a repeated undo can be recognised downstream."""
    _require_single_tool(tool_specs, code="compensation_tool_count")
    tool = str(tool_specs[0].get("name") or "")
    step = await run_commit_step(
        worker_definition=worker_definition,
        arguments=arguments,
        tool_specs=tool_specs,
        context=context,
        output_schema=tool_specs[0].get("output_schema"),
        idempotency_key=idempotency_key,
    )
    data = business_data_from_step_output(step.output) or {}
    logger.info("Compensation invoked %s once for rollback.", tool)
    return CompensationResult(
        output={
            "rollback_status": "completed",
            "data": data,
            "tool_results": [{"tool": tool, "result": json.dumps(data, default=str)}],
        }
    )
