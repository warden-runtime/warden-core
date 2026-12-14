"""Each engine transition writes each row at most once (coalesced step writes).

Covers dispatch, HITL hold / approve / reject / retry, policy denial, validation,
``when.cel`` failures, and operator retries. Asserts UPDATE counts per primary key.
"""

from __future__ import annotations

import pytest
from common.messaging.postgres import _assemble_consumer_payload
from common.models import (
    EventType,
    OutboxEvent,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.topics import TOPIC_WORKER_COMMANDS
from engine.hitl_decisions import enqueue_hitl_retry
from engine.logic import process_saga_event, trigger_step
from engine.recovery import enqueue_retry_forward, enqueue_step_retry
from tests.factories import create_saga_with_steps
from tortoise.transactions import in_transaction

pytestmark = pytest.mark.postgres

STEP_TABLE, SAGA_TABLE = "saga_step_instances", "saga_instances"


async def _intern_deny_policy():
    from common.catalog_artifacts import intern_artifact

    return await intern_artifact(
        namespace="default",
        kind="policy",
        ref="deny.yaml",
        body={"name": "deny", "version": "1", "cel": "false"},
    )


def _event(saga, event_type: str, step=None, **extra) -> dict:
    ev = {"event_type": event_type, "saga_trace_id": saga.trace_id, "namespace": saga.namespace}
    if step is not None:
        ev["step_span_id"] = step.span_id
    return {**ev, **extra}


def _completed(saga, step) -> dict:
    return _event(saga, "STEP_COMPLETED", step, output={"data": {"ok": True}})


async def _saga(n: int = 3, *, saga_status=SagaStatus.RUNNING, first=StepStatus.IN_PROGRESS):
    saga, steps = await create_saga_with_steps(step_count=n, status=saga_status)
    steps[0].status = first
    await steps[0].save(update_fields=["status"])
    return saga, steps


async def _set(step, **fields) -> None:
    for name, value in fields.items():
        setattr(step, name, value)
    await step.save(update_fields=list(fields))


async def _reload(step) -> SagaStepInstance:
    return await SagaStepInstance.get(span_id=step.span_id)


def _assert_each_row_written_once(rec, *, expect_steps: set[str]) -> None:
    steps = rec.updates_per_row(STEP_TABLE, "span_id")
    sagas = rec.updates_per_row(SAGA_TABLE, "trace_id")
    assert set(steps) == expect_steps, rec.describe()
    assert all(n == 1 for n in steps.values()), (steps, rec.describe())
    assert all(n == 1 for n in sagas.values()), (sagas, rec.describe())


async def _commands(saga, step) -> list[OutboxEvent]:
    return await OutboxEvent.filter(
        saga_trace_id=saga.trace_id,
        destination_topic=TOPIC_WORKER_COMMANDS,
        step_span_id=step.span_id,
    )


# --- forward dispatch ------------------------------------------------------------------


async def test_saga_started_dispatch_writes_step_once(sql_recorder):
    saga, steps = await _saga(first=StepStatus.PENDING, saga_status=SagaStatus.PENDING)
    async with sql_recorder.recording():
        await process_saga_event(_event(saga, "SAGA_STARTED"))

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id})
    dispatched = await _reload(steps[0])
    assert dispatched.status == StepStatus.IN_PROGRESS
    assert dispatched.started_at is not None
    assert dispatched.resolved_arguments == {}
    assert "dispatch_perf_anchor" in str(dispatched.pending_engine_timing)
    assert len(await _commands(saga, steps[0])) == 1


async def test_step_completed_then_dispatch_writes_each_step_once(sql_recorder):
    saga, steps = await _saga()
    await _set(steps[1], parameters_spec={"pid": {"from": "$.input.patient_id"}})
    async with sql_recorder.recording():
        await process_saga_event(_completed(saga, steps[0]))

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id, steps[1].span_id})
    assert (await _reload(steps[1])).resolved_arguments == {"pid": "123"}


async def test_dispatch_validation_error_writes_step_once(sql_recorder):
    saga, steps = await _saga()
    await _set(steps[1], parameters_spec={"x": {"from": "$.input.does_not_exist"}})
    async with sql_recorder.recording():
        await process_saga_event(_completed(saga, steps[0]))

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id, steps[1].span_id})
    failed = await _reload(steps[1])
    assert failed.status == StepStatus.FAILED
    assert failed.error_details["code"] == "VALIDATION_ERROR"
    assert failed.started_at is not None  # the IN_PROGRESS transition rode along


async def test_when_cel_error_writes_step_once(sql_recorder):
    saga, steps = await _saga()
    await _set(steps[1], when_cel="steps.nope.output.x == 1")
    async with sql_recorder.recording():
        await process_saga_event(_completed(saga, steps[0]))

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id, steps[1].span_id})
    failed = await _reload(steps[1])
    assert failed.status == StepStatus.FAILED
    assert failed.error_details["code"] == "WHEN_EVALUATION_FAILED"


# --- policy gates ----------------------------------------------------------------------


async def test_before_commit_policy_denial_writes_step_once(sql_recorder, monkeypatch):
    # Timing buckets are only stored when >= 1 ms and CEL can evaluate faster than that:
    # pin the policy timer so the "timing rides along with the failure write" check is exact.
    monkeypatch.setattr("engine.logic.elapsed_ms", lambda _since: 5)
    saga, steps = await _saga()
    await _set(
        steps[1],
        step_kind="commit",
        tools_allow=[{"name": "post_comment"}],
        policy_name="deny.yaml",
        policy_artifact_id=await _intern_deny_policy(),
    )
    async with sql_recorder.recording():
        await process_saga_event(_completed(saga, steps[0]))

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id, steps[1].span_id})
    denied = await _reload(steps[1])
    assert denied.status == StepStatus.FAILED
    assert denied.error_details["code"] == "POLICY_COMMIT_DENIED"
    assert denied.execution_timing["engine"]["policy_ms"] == 5
    assert denied.resolved_arguments == {} and denied.started_at is not None
    assert await _commands(saga, steps[1]) == []


async def test_after_reason_policy_denial_writes_step_once(sql_recorder):
    saga, steps = await _saga()
    await _set(
        steps[0],
        policy_name="deny.yaml",
        policy_artifact_id=await _intern_deny_policy(),
    )
    async with sql_recorder.recording():
        await process_saga_event(_completed(saga, steps[0]))

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id})
    denied = await _reload(steps[0])
    assert denied.error_details["code"] == "POLICY_REASON_DENIED"
    assert "policy_ms" in (denied.execution_timing or {}).get("engine", {})


# --- HITL: reason step (review of output) ----------------------------------------------


async def _held_reason_step(sql_recorder=None):
    saga, steps = await _saga()
    await _set(steps[0], hitl_required=True)
    await process_saga_event(_completed(saga, steps[0]))
    assert (await _reload(steps[0])).status == StepStatus.AWAITING_HUMAN
    return saga, steps


async def test_reason_hitl_hold_writes_step_and_saga_once(sql_recorder):
    saga, steps = await _saga()
    await _set(steps[0], hitl_required=True)
    async with sql_recorder.recording():
        await process_saga_event(_completed(saga, steps[0]))

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id})
    held = await _reload(steps[0])
    assert held.status == StepStatus.AWAITING_HUMAN
    assert held.pending_review_payload == {"data": {"ok": True}}
    assert held.hitl_review_started_at is not None
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.AWAITING_HUMAN


async def test_reason_hitl_approve_writes_saga_once(sql_recorder):
    saga, steps = await _held_reason_step()
    async with sql_recorder.recording():
        await process_saga_event(_event(saga, "HUMAN_APPROVED", steps[0]))

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id, steps[1].span_id})
    row = await SagaInstance.get(trace_id=saga.trace_id)
    assert row.status == SagaStatus.RUNNING
    assert row.context["steps"][steps[0].step_id] is not None
    assert (await _reload(steps[1])).status == StepStatus.IN_PROGRESS


async def test_reason_hitl_reject_writes_step_once(sql_recorder):
    saga, steps = await _held_reason_step()
    async with sql_recorder.recording():
        await process_saga_event(
            _event(saga, "HUMAN_REJECTED", steps[0], error_details={"code": "HUMAN_REJECTED"})
        )

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id})
    assert (await _reload(steps[0])).status == StepStatus.FAILED


async def test_human_retry_writes_step_once(sql_recorder):
    """Reset + retry counter + re-dispatch: was five UPDATEs of the held step."""
    saga, steps = await _held_reason_step()
    prior_key = (await _reload(steps[0])).idempotency_key
    async with sql_recorder.recording():
        await process_saga_event(
            _event(saga, "HUMAN_RETRY", steps[0], retry_guidance="be more careful")
        )

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id})
    retried = await _reload(steps[0])
    assert retried.status == StepStatus.IN_PROGRESS
    assert retried.hitl_retry_count == 1
    assert retried.idempotency_key != prior_key
    assert retried.pending_review_payload is None and retried.hitl_review_started_at is None
    assert retried.output_payload is None and retried.error_details is None
    assert retried.resolved_arguments["_hitl_retry"]["guidance"] == "be more careful"
    assert "dispatch_perf_anchor" in str(retried.pending_engine_timing)
    # The re-dispatched command carries the rotated key.
    keys = [c.idempotency_key for c in await _commands(saga, steps[0])]
    assert retried.idempotency_key in keys
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.RUNNING


async def _deliver_latest(saga, event_type: str) -> dict:
    """Ingest the newest engine-events outbox row of ``event_type`` through the real
    consumer payload assembly (what the outbox consumer hands to process_saga_event)."""
    row = (
        await OutboxEvent.filter(saga_trace_id=saga.trace_id, event_type=event_type)
        .order_by("-created_at")
        .first()
        .values()
    )
    payload = _assemble_consumer_payload(row)
    await process_saga_event(dict(payload))
    return payload


async def test_repeated_human_retries_are_each_applied_once(sql_recorder):
    """Every retry request is applied (up to hitl_max_retries); each writes the step once.

    Regression: all HUMAN_RETRY events of one step shared the ingest dedup key, so every
    retry after the first was silently dropped while the API reported it as queued.
    """
    saga, steps = await _held_reason_step()
    for attempt in (1, 2, 3):
        queued = await enqueue_hitl_retry(
            trace_id=saga.trace_id, step_span_id=steps[0].span_id, namespace=saga.namespace
        )
        assert queued["status"] == "queued"
        async with sql_recorder.recording():
            await _deliver_latest(saga, "HUMAN_RETRY")
        _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id})
        retried = await _reload(steps[0])
        assert (retried.status, retried.hitl_retry_count) == (StepStatus.IN_PROGRESS, attempt)
        await process_saga_event(_completed(saga, steps[0]))  # worker result → held again
    commands = await _commands(saga, steps[0])
    assert len(commands) == 3  # one re-dispatch per retry (step 0 starts already IN_PROGRESS)
    assert len({c.idempotency_key for c in commands}) == 3  # each with its own rotated key


async def test_redelivered_human_retry_request_is_still_deduplicated():
    saga, steps = await _held_reason_step()
    await enqueue_hitl_retry(
        trace_id=saga.trace_id, step_span_id=steps[0].span_id, namespace=saga.namespace
    )
    payload = await _deliver_latest(saga, "HUMAN_RETRY")
    await process_saga_event(_completed(saga, steps[0]))  # held again
    await process_saga_event(dict(payload))  # same request delivered again (at-least-once)

    held = await _reload(steps[0])
    assert (held.status, held.hitl_retry_count) == (StepStatus.AWAITING_HUMAN, 1)


# --- HITL: commit step (review of arguments) -------------------------------------------


async def _commit_hitl_saga():
    saga, steps = await _saga(first=StepStatus.PENDING, saga_status=SagaStatus.PENDING)
    await _set(steps[0], step_kind="commit", tools_allow=[{"name": "post_comment"}])
    await _set(steps[0], hitl_required=True)
    return saga, steps


async def test_commit_hitl_hold_at_dispatch_writes_step_once(sql_recorder):
    """IN_PROGRESS + resolved arguments + hold + schedule timing: was four UPDATEs."""
    saga, steps = await _commit_hitl_saga()
    async with sql_recorder.recording():
        await process_saga_event(_event(saga, "SAGA_STARTED"))

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id})
    held = await _reload(steps[0])
    assert held.status == StepStatus.AWAITING_HUMAN
    assert held.started_at is not None and held.resolved_arguments == {}
    assert await _commands(saga, steps[0]) == []
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.AWAITING_HUMAN


async def test_commit_hitl_hold_keeps_schedule_timing(sql_recorder):
    """Schedule buckets are merged into execution_timing within the hold's single write."""
    saga, steps = await _commit_hitl_saga()
    async with in_transaction() as conn:
        locked = await SagaInstance.filter(trace_id=saga.trace_id).using_db(conn).first()
        step = await SagaStepInstance.filter(span_id=steps[0].span_id).using_db(conn).first()
        async with sql_recorder.recording():
            await trigger_step(
                locked, 0, conn, schedule_engine_add={"when_cel_ms": 7}, locked_step=step
            )
    assert sql_recorder.updates_per_row(STEP_TABLE, "span_id") == {steps[0].span_id: 1}
    held = await _reload(steps[0])
    assert held.status == StepStatus.AWAITING_HUMAN
    assert held.execution_timing["engine"]["when_cel_ms"] == 7


async def test_commit_hitl_approve_writes_step_once(sql_recorder):
    saga, steps = await _commit_hitl_saga()
    await process_saga_event(_event(saga, "SAGA_STARTED"))
    async with sql_recorder.recording():
        await process_saga_event(_event(saga, "HUMAN_APPROVED", steps[0]))

    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id})
    assert [c.event_type for c in await _commands(saga, steps[0])] == ["DO_COMMIT"]


async def test_commit_human_retry_writes_step_once(sql_recorder):
    saga, steps = await _commit_hitl_saga()
    await process_saga_event(_event(saga, "SAGA_STARTED"))
    async with sql_recorder.recording():
        await process_saga_event(_event(saga, "HUMAN_RETRY", steps[0]))

    # A commit step with hitl_required is re-held at re-dispatch: still a single write.
    _assert_each_row_written_once(sql_recorder, expect_steps={steps[0].span_id})
    again = await _reload(steps[0])
    assert again.status == StepStatus.AWAITING_HUMAN
    assert again.hitl_retry_count == 1


# --- operator recovery -----------------------------------------------------------------


async def test_operator_retry_forward_writes_step_once(sql_recorder):
    saga, steps = await _saga(saga_status=SagaStatus.AWAITING_RECOVERY, first=StepStatus.FAILED)
    await _set(steps[0], error_details={"code": "TOOL_ERROR"}, on_failure_strategy="await_operator")
    prior_key = steps[0].idempotency_key
    async with sql_recorder.recording():
        result = await enqueue_retry_forward(
            namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=steps[0].span_id
        )

    assert result["status"] == "scheduled"
    steps_written = sql_recorder.updates_per_row(STEP_TABLE, "span_id")
    assert steps_written == {steps[0].span_id: 1}, sql_recorder.describe()
    retried = await _reload(steps[0])
    assert retried.status == StepStatus.IN_PROGRESS
    assert retried.idempotency_key != prior_key and retried.error_details is None
    assert retried.idempotency_key in [c.idempotency_key for c in await _commands(saga, steps[0])]


async def test_operator_retry_step_schedule_writes_step_once(sql_recorder):
    saga, steps = await _saga()  # step 0 IN_PROGRESS, no outbox command / claim → reschedule
    prior_key = steps[0].idempotency_key
    async with sql_recorder.recording():
        result = await enqueue_step_retry(
            namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=steps[0].span_id
        )

    assert result["status"] == "scheduled"
    steps_written = sql_recorder.updates_per_row(STEP_TABLE, "span_id")
    assert steps_written == {steps[0].span_id: 1}, sql_recorder.describe()
    retried = await _reload(steps[0])
    assert retried.idempotency_key != prior_key
    assert retried.idempotency_key in [c.idempotency_key for c in await _commands(saga, steps[0])]


async def test_event_type_coverage_smoke():
    """Guard against the enum changing under these tests (HITL event names used above)."""
    assert {e.value for e in EventType} >= {"HUMAN_APPROVED", "HUMAN_REJECTED", "HUMAN_RETRY"}
