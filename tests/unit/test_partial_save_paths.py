"""End-to-end coverage for engine paths that persist rows with partial ``save(update_fields=...)``.

Each test drives ``process_saga_event`` through a path the rest of the suite does not reach and
asserts the persisted end state. The autouse lost-write guard (tests/lost_write_guard.py) also
fails the test if any field changed in memory on these paths is left out of a partial save.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from common.models import OutboxEvent, SagaInstance, SagaStatus, SagaStepInstance, StepStatus
from engine.logic import process_saga_event
from tests.factories import TEST_COMPENSATION_DEF, create_saga_with_steps


def _event(
    saga: SagaInstance, event_type: str, step: SagaStepInstance | None = None, **extra
) -> dict:
    ev = {
        "event_type": event_type,
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        **extra,
    }
    if step is not None:
        ev["step_span_id"] = step.span_id
    return ev


async def _reload(step: SagaStepInstance) -> SagaStepInstance:
    return await SagaStepInstance.get(span_id=step.span_id)


@pytest.mark.asyncio
async def test_commit_step_hitl_hold_then_approve_persists_dispatch_state():
    """trigger_step holds a HITL commit step; HUMAN_APPROVED dispatches DO_COMMIT."""
    saga, steps = await create_saga_with_steps(step_count=2, status=SagaStatus.PENDING)
    commit = steps[0]
    commit.step_kind = "commit"
    commit.tools_allow = [{"name": "post_comment"}]
    commit.hitl_required = True
    await commit.save()

    await process_saga_event(_event(saga, "SAGA_STARTED"))
    held = await _reload(commit)
    assert held.status == StepStatus.AWAITING_HUMAN
    assert held.pending_review_payload == {}
    assert held.hitl_review_started_at is not None
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.AWAITING_HUMAN

    await process_saga_event(_event(saga, "HUMAN_APPROVED", commit))
    approved = await _reload(commit)
    assert approved.status == StepStatus.IN_PROGRESS
    assert approved.pending_review_payload is None
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.RUNNING
    assert (
        await OutboxEvent.filter(saga_trace_id=saga.trace_id, event_type="DO_COMMIT").count() == 1
    )


@pytest.mark.asyncio
async def test_compensation_failed_marks_undo_row_and_saga_failed():
    """STEP_FAILED schedules an undo row; COMPENSATION_FAILED fails it and the saga."""
    saga, steps = await create_saga_with_steps(step_count=2, status=SagaStatus.RUNNING)
    steps[0].status = StepStatus.COMPLETED
    steps[0].compensation_definition = TEST_COMPENSATION_DEF
    steps[0].call_sent_at = datetime.now(UTC)
    await steps[0].save()
    steps[1].status = StepStatus.IN_PROGRESS
    await steps[1].save()

    await process_saga_event(_event(saga, "STEP_FAILED", steps[1], error_code="TOOL_ERROR"))
    undo = await SagaStepInstance.get(
        saga_trace_id=saga.trace_id, compensates_span_id=steps[0].span_id
    )
    assert undo.status == StepStatus.COMPENSATING

    await process_saga_event(
        _event(
            saga,
            "COMPENSATION_FAILED",
            undo,
            error_code="UNDO_FAILED",
            error_details={"message": "nope"},
        )
    )
    failed_undo = await _reload(undo)
    assert failed_undo.status == StepStatus.FAILED
    assert (failed_undo.error_code, failed_undo.error_details) == (
        "UNDO_FAILED",
        {"message": "nope"},
    )
    assert failed_undo.end_time is not None
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.FAILED
    assert (
        await OutboxEvent.filter(saga_trace_id=saga.trace_id, event_type="SAGA_FAILED").count() == 1
    )


@pytest.mark.asyncio
async def test_compensation_build_error_fails_forward_step_and_saga():
    """An undo command that cannot be built marks the forward row FAILED with the build error."""
    saga, steps = await create_saga_with_steps(step_count=2, status=SagaStatus.RUNNING)
    bad_span = "zz" + steps[0].span_id[2:]  # not hex: DoCompensationCommand rejects it
    await steps[0].delete()
    await SagaStepInstance.create(
        span_id=bad_span,
        saga=saga,
        saga_trace_id=saga.trace_id,
        namespace=saga.namespace,
        step_id="step_0",
        step_name="step_0",
        order_index=0,
        forward_seq=0,
        idempotency_key=f"{saga.trace_id}-bad-0",
        timeout_seconds=300,
        worker="test-worker",
        worker_version="1.0.0",
        step_kind="reason",
        status=StepStatus.COMPLETED,
        compensation_definition=TEST_COMPENSATION_DEF,
        call_sent_at=datetime.now(UTC),
    )
    steps[1].status = StepStatus.IN_PROGRESS
    await steps[1].save()

    await process_saga_event(_event(saga, "STEP_FAILED", steps[1], error_code="TOOL_ERROR"))

    forward = await SagaStepInstance.get(span_id=bad_span)
    assert forward.status == StepStatus.FAILED
    assert forward.error_code == "COMPENSATION_BUILD_ERROR"
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.FAILED


@pytest.mark.asyncio
async def test_after_reason_policy_denial_fails_step_with_denial_code():
    """after_reason policy returning false fails the reason step (and the saga: nothing to undo)."""
    saga, steps = await create_saga_with_steps(step_count=2, status=SagaStatus.RUNNING)
    from common.catalog_artifacts import intern_artifact

    steps[0].status = StepStatus.IN_PROGRESS
    steps[0].policy_name = "deny-all.yaml"
    steps[0].policy_artifact_id = await intern_artifact(
        namespace=saga.namespace,
        kind="policy",
        ref="deny-all.yaml",
        body={"name": "deny-all", "version": "1", "cel": "false"},
    )
    await steps[0].save()

    await process_saga_event(
        _event(saga, "STEP_COMPLETED", steps[0], output={"data": {"ok": True}})
    )

    denied = await _reload(steps[0])
    assert denied.status == StepStatus.FAILED
    assert denied.error_code == "POLICY_REASON_DENIED"
    assert (denied.execution_timing or {}).get("engine", {}).get("policy_ms") is not None
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.FAILED
