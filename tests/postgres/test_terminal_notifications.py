"""Terminal notifications (SAGA_COMPLETED / SAGA_FAILED / SAGA_COMPENSATED).

The engine writes one of these to ``engine-events`` in the same transaction that moves a saga
to a terminal status, so plugins and other outbox readers can observe the outcome. The engine
consumes the topic too, but ingesting the notification is a no-op: the state it announces is
already committed. Ingest must not write a dedup row, lock the saga, or perform other writes.

A ``SAGA_COMPLETED`` for a saga that is *not* ``COMPLETED`` is rejected and never changes the
saga (the engine never emits that shape for a non-COMPLETED instance).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from common.models import (
    OutboxEvent,
    ProcessedIngestEvent,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.topics import TOPIC_ORCHESTRATOR_EVENTS
from engine.logic import SagaCompletedRejectedError, process_saga_event
from tests.factories import TEST_COMPENSATION_DEF, create_saga_with_steps
from tortoise.transactions import in_transaction

pytestmark = pytest.mark.postgres

NOTIFICATION_FOR_STATUS = {
    "SAGA_COMPLETED": SagaStatus.COMPLETED,
    "SAGA_FAILED": SagaStatus.FAILED,
    "SAGA_COMPENSATED": SagaStatus.COMPENSATED,
}


def _event(saga, event_type: str, step=None, **extra) -> dict:
    ev = {"event_type": event_type, "saga_trace_id": saga.trace_id, "namespace": saga.namespace}
    if step is not None:
        ev["step_span_id"] = step.span_id
    return {**ev, **extra}


async def _started(n: int):
    saga, _ = await create_saga_with_steps(step_count=n, status=SagaStatus.PENDING)
    await process_saga_event(_event(saga, "SAGA_STARTED"))
    steps = await SagaStepInstance.filter(saga_trace_id=saga.trace_id).order_by("forward_seq")
    return saga, steps


async def _notifications(saga) -> list[OutboxEvent]:
    return await OutboxEvent.filter(
        saga_trace_id=saga.trace_id,
        destination_topic=TOPIC_ORCHESTRATOR_EVENTS,
        event_type__in=list(NOTIFICATION_FOR_STATUS),
    )


# --- still emitted ---------------------------------------------------------------------


async def test_completed_saga_emits_saga_completed():
    saga, steps = await _started(1)
    await process_saga_event(_event(saga, "STEP_COMPLETED", steps[0], output={"data": {}}))

    (row,) = await _notifications(saga)
    assert row.event_type == "SAGA_COMPLETED"
    assert row.payload["status"] == "SAGA_COMPLETED"
    assert row.payload["saga_trace_id"] == saga.trace_id


async def test_failed_saga_emits_saga_failed():
    saga, steps = await _started(2)
    await process_saga_event(_event(saga, "STEP_FAILED", steps[0], error_code="TOOL_ERROR"))

    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.FAILED
    (row,) = await _notifications(saga)
    assert row.event_type == "SAGA_FAILED"
    assert row.payload["output"]["error_code"] == "TOOL_ERROR"


async def test_compensated_saga_emits_saga_compensated():
    saga, steps = await _started(3)
    steps[0].compensation_definition = TEST_COMPENSATION_DEF
    steps[0].call_sent_at = datetime.now(UTC)
    await steps[0].save(update_fields=["compensation_definition", "call_sent_at"])
    await process_saga_event(_event(saga, "STEP_COMPLETED", steps[0], output={"data": {}}))
    await process_saga_event(_event(saga, "STEP_FAILED", steps[1], error_code="TOOL_ERROR"))
    undo = await SagaStepInstance.get(compensates_span_id=steps[0].span_id)
    await process_saga_event(_event(saga, "STEP_COMPENSATED", undo, output={"data": {}}))

    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPENSATED
    (row,) = await _notifications(saga)
    assert row.event_type == "SAGA_COMPENSATED"
    assert row.payload["output"]["outcome"] == "STATE_RESTORED"


# --- ingesting them is free --------------------------------------------------------------


@pytest.mark.parametrize("event_type", list(NOTIFICATION_FOR_STATUS))
async def test_ingest_takes_no_lock_and_writes_nothing(sql_recorder, event_type):
    saga, _ = await create_saga_with_steps(step_count=3, status=NOTIFICATION_FOR_STATUS[event_type])

    async with sql_recorder.recording():
        await process_saga_event(_event(saga, event_type))
        await process_saga_event(_event(saga, event_type))  # redelivery is just as free

    assert sql_recorder.count("INSERT") == 0, sql_recorder.describe()
    assert sql_recorder.count("UPDATE") == 0, sql_recorder.describe()
    assert sql_recorder.count("DELETE") == 0, sql_recorder.describe()
    assert not any(s.locked for s in sql_recorder.statements), sql_recorder.describe()
    assert await ProcessedIngestEvent.all().count() == 0
    selects = [s for s in sql_recorder.statements if s.kind == "SELECT" and s.table != "-"]
    if event_type == "SAGA_COMPLETED":
        # one status probe per delivery: "is the saga already COMPLETED?"
        assert [s.table for s in selects] == ["saga_instances"] * 2
        assert all(s.sql.split(" FROM ")[0].count(",") == 0 for s in selects), selects
    else:
        assert selects == []
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == NOTIFICATION_FOR_STATUS[
        event_type
    ]


@pytest.mark.parametrize("event_type", list(NOTIFICATION_FOR_STATUS))
async def test_ingest_is_not_blocked_by_a_held_saga_lock(event_type):
    saga, _ = await create_saga_with_steps(step_count=2, status=NOTIFICATION_FOR_STATUS[event_type])
    locked, release = asyncio.Event(), asyncio.Event()

    async def hold_saga_lock() -> None:
        async with in_transaction() as conn:
            await (
                SagaInstance.filter(trace_id=saga.trace_id)
                .using_db(conn)
                .select_for_update()
                .first()
            )
            locked.set()
            await release.wait()

    holder = asyncio.create_task(hold_saga_lock())
    try:
        await asyncio.wait_for(locked.wait(), timeout=5)
        await asyncio.wait_for(process_saga_event(_event(saga, event_type)), timeout=2)
    finally:
        release.set()
        await holder


NOT_COMPLETED = [status for status in SagaStatus if status != SagaStatus.COMPLETED]


@pytest.mark.parametrize("status", NOT_COMPLETED)
async def test_saga_completed_for_a_saga_that_is_not_completed_is_rejected(sql_recorder, status):
    """A forged / foreign SAGA_COMPLETED must never complete (or otherwise touch) a saga."""
    saga, steps = await create_saga_with_steps(step_count=3, status=status)
    steps[0].status = StepStatus.IN_PROGRESS
    await steps[0].save(update_fields=["status"])

    async with sql_recorder.recording():
        with pytest.raises(SagaCompletedRejectedError, match=status.value):
            await process_saga_event(_event(saga, "SAGA_COMPLETED"))

    assert sql_recorder.count("INSERT") == 0, sql_recorder.describe()
    assert sql_recorder.count("UPDATE") == 0, sql_recorder.describe()
    assert not any(s.locked for s in sql_recorder.statements), sql_recorder.describe()
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == status
    after = await SagaStepInstance.filter(saga_trace_id=saga.trace_id).order_by("forward_seq")
    assert [s.status for s in after] == [StepStatus.IN_PROGRESS] + [s.status for s in steps[1:]]
    assert await ProcessedIngestEvent.all().count() == 0
    assert await _notifications(saga) == []  # nothing re-announced


async def test_forged_saga_completed_fails_its_outbox_row_and_the_saga_keeps_running(monkeypatch):
    """Through the real engine consumer: the rejected row is marked FAILED (operator-visible),
    the saga is untouched and keeps advancing on genuine events."""
    from common.config import get_settings
    from common.contracts import SagaEventPayload
    from common.models import OutboxStatus
    from common.outbox import emit_saga_event
    from common.plugins.registry import get_registry

    monkeypatch.setattr(get_settings(), "outbox_poll_interval_s", 0.05)
    saga, steps = await _started(2)
    forged = SagaEventPayload(
        namespace=saga.namespace, saga_trace_id=saga.trace_id, status="SAGA_COMPLETED"
    )
    await emit_saga_event(
        topic=TOPIC_ORCHESTRATOR_EVENTS, event_type="SAGA_COMPLETED", payload_schema=forged
    )

    consumer = get_registry().messaging.create_consumer(
        TOPIC_ORCHESTRATOR_EVENTS, "engine_consumer_group", process_saga_event, max_in_flight=2
    )
    task = asyncio.create_task(consumer.start())
    try:
        rejected_row = OutboxEvent.filter(event_type="SAGA_COMPLETED", status=OutboxStatus.FAILED)
        async with asyncio.timeout(10):
            while not await rejected_row.exists():  # noqa: ASYNC110 — polls DB state
                await asyncio.sleep(0.05)
        assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.RUNNING

        # a genuine result still advances the saga
        await process_saga_event(_event(saga, "STEP_COMPLETED", steps[0], output={"data": {}}))
        assert (
            await SagaStepInstance.get(span_id=steps[1].span_id)
        ).status == StepStatus.IN_PROGRESS
    finally:
        await consumer.stop()
        await asyncio.wait_for(task, timeout=10)


async def test_notification_for_an_unknown_saga_is_skipped():
    from tests.factories import SagaDataFactory

    ghost = SagaDataFactory.stub()
    for event_type in ("SAGA_FAILED", "SAGA_COMPENSATED"):
        await process_saga_event(_event(ghost, event_type))
    assert await ProcessedIngestEvent.all().count() == 0
