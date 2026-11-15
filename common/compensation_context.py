"""Shared compensation context hydration (engine scheduling and worker execution)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from common.models import SagaInstance, SagaStepInstance

from common.models import StepStatus
from common.step_output import business_data_from_step_output, wrap_step_output_data
from common.utils import coerce_dict

# JSONPath / saga context key for rollback metadata (safe defaults on dirty failures).
COMPENSATION_METADATA_KEY = "_compensation"

# Injected into MCP tool arguments so external APIs can dedupe redelivered side effects.
WARDEN_TOOL_IDEMPOTENCY_KEY = "warden_idempotency_key"


def forward_tool_idempotency_key(*, trace_id: str, span_id: str) -> str:
    """Stable tool-layer key for a forward step instance (ledger span_id, not command key)."""
    return f"fwd-{trace_id}-{span_id}"


def step_output_for_saga_context(output: dict[str, Any] | None) -> dict[str, Any]:
    """Canonical ``{ \"data\": <dict> }`` for ``context.steps`` (drops non-data envelope keys)."""
    raw = output if isinstance(output, dict) else {}
    inner = business_data_from_step_output(raw)
    return wrap_step_output_data(dict(inner) if inner is not None else {})


def effective_forward_step_output(step: SagaStepInstance) -> dict[str, Any] | None:
    """Output payload used when compensating a forward step."""
    out = step.output_payload or step.pending_review_payload
    return out if isinstance(out, dict) else None


def forward_step_has_rollback_output(step: SagaStepInstance) -> bool:
    """True when the forward row has structured output usable for JSONPath rollback."""
    merged = effective_forward_step_output(step)
    if not merged:
        return False
    inner = business_data_from_step_output(merged)
    return bool(inner) if inner is not None else bool(merged)


def is_dirty_forward_step(step: SagaStepInstance) -> bool:
    """Forward step failed without a reliable completed output (timeout / crash)."""
    if step.status == StepStatus.TIMED_OUT:
        return True
    details = step.error_details if isinstance(step.error_details, dict) else {}
    return details.get("code") == "SYSTEM_CRASH"


def build_compensation_metadata(
    forward: SagaStepInstance,
    *,
    undo_span_id: str,
    idempotency_key: str,
) -> dict[str, Any]:
    """Structured rollback metadata for JSONPath context and tool fencing."""
    has_output = forward_step_has_rollback_output(forward)
    dirty = is_dirty_forward_step(forward)
    return {
        "undo_span_id": undo_span_id,
        "forward_span_id": forward.span_id,
        "forward_step_id": forward.step_id,
        "forward_order_index": forward.order_index,
        "forward_seq": forward.forward_seq,
        "forward_loop_id": forward.loop_id,
        "forward_iteration": forward.iteration,
        "forward_status": str(forward.status),
        "idempotency_key": idempotency_key,
        "has_forward_output": has_output,
        "blind_cleanup": not has_output,
        "dirty_failure": dirty,
    }


def _attach_forward_step_output_layer(
    ctx: dict[str, Any],
    step: SagaStepInstance,
) -> None:
    """Ensure ``context.steps[step_id].output`` exists for JSONPath resolution."""
    if not step.step_id:
        return
    merged = step.output_payload or step.pending_review_payload
    steps_layer: dict[str, Any] = dict(ctx.get("steps") or {})
    entry: dict[str, Any] = dict(steps_layer.get(step.step_id) or {})
    entry["output"] = step_output_for_saga_context(merged if isinstance(merged, dict) else None)
    if isinstance(merged, dict) and isinstance(merged.get("facts"), dict):
        entry["facts"] = dict(merged["facts"])
    steps_layer[step.step_id] = entry
    ctx["steps"] = steps_layer


def compensation_parameter_context(
    saga: SagaInstance,
    step: SagaStepInstance,
    *,
    undo_span_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Build saga-like context for resolving compensation ``with`` JSONPaths.

    Uses the forward row's saved ``output_payload`` / ``resolved_arguments`` for the
    compensated ``step_id`` so loop iterations do not bleed live ``context.steps``.
    """
    base_input = coerce_dict((saga.context or {}).get("input")) if saga.context else {}
    ctx: dict[str, Any] = {
        "input": base_input,
        "steps": {},
    }
    if isinstance(step.resolved_arguments, dict) and step.resolved_arguments:
        ctx["arguments"] = dict(step.resolved_arguments)
    _attach_forward_step_output_layer(ctx, step)
    if undo_span_id and idempotency_key:
        ctx[COMPENSATION_METADATA_KEY] = build_compensation_metadata(
            step,
            undo_span_id=undo_span_id,
            idempotency_key=idempotency_key,
        )
    return ctx


def fence_tool_arguments(
    original_input: dict[str, Any],
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Copy tool args and inject ``warden_idempotency_key`` when absent."""
    fenced = dict(original_input or {})
    if idempotency_key and WARDEN_TOOL_IDEMPOTENCY_KEY not in fenced:
        fenced[WARDEN_TOOL_IDEMPOTENCY_KEY] = idempotency_key
    return fenced


# Backward-compatible alias (compensation call sites / older imports).
fence_compensation_tool_arguments = fence_tool_arguments


def worker_snapshot_for_compensation(worker_version: str) -> dict[str, Any]:
    """Freeze the compensation worker version on the undo command (checked at execute time).

    Built from the resolved version, without reading the worker definition row: the row would
    be looked up by this very version, and the worker loads (and validates) the definition
    itself when it executes the command.
    """
    return {"version": worker_version}
