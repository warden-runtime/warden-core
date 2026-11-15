"""Engine ingest dedup (``processed_ingest_events``) on Postgres.

A duplicate delivery must be detected without a unique violation: on Postgres a failed
statement aborts the whole transaction, so the ``on_ingest_deduplicated`` hook (which receives
that transaction's ``conn``) could not run a single query, and an audit row written there
would be silently rolled back.
"""

from __future__ import annotations

import asyncio

import pytest
from common.models import (
    OutboxEvent,
    ProcessedIngestEvent,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.plugins import register_engine_hooks
from common.plugins.noop import NoOpEngineLifecycleHooks
from common.topics import TOPIC_WORKER_COMMANDS
from engine.logic import process_saga_event
from tests.factories import create_saga_with_steps

pytestmark = pytest.mark.postgres

AUDIT_TOPIC = "test-ingest-dedup-audit"


class _DedupAuditHooks(NoOpEngineLifecycleHooks):
    """Writes an audit row on ``conn`` for each dedup, like an enterprise audit plugin."""

    def __init__(self) -> None:
        self.dedup_reasons: list[str] = []

    async def on_ingest_deduplicated(self, *, conn, saga_trace_id, dedup_reason, **kwargs):
        self.dedup_reasons.append(dedup_reason)
        await OutboxEvent.create(
            namespace="default",
            saga_trace_id=saga_trace_id,
            step_span_id="",
            event_type="INGEST_DEDUPLICATED",
            destination_topic=AUDIT_TOPIC,
            idempotency_key=f"audit-{len(self.dedup_reasons)}",
            payload={"reason": dedup_reason},
            using_db=conn,
        )


class _SlowTransitionHooks(_DedupAuditHooks):
    """Holds the first handler's transaction open so a concurrent duplicate must wait."""

    async def on_step_transition(self, **kwargs):
        await asyncio.sleep(0.3)


async def _running_saga(n_steps: int = 3):
    saga, steps = await create_saga_with_steps(step_count=n_steps, status=SagaStatus.RUNNING)
    for i, step in enumerate(steps):
        step.status = StepStatus.IN_PROGRESS if i == 0 else StepStatus.PENDING
        await step.save(update_fields=["status"])
    return saga, steps


def _step_completed(saga, step) -> dict:
    return {
        "event_type": "STEP_COMPLETED",
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        "step_span_id": step.span_id,
        "output": {"data": {"ok": True}},
    }


async def test_first_delivery_records_dedup_key():
    saga, steps = await _running_saga()

    await process_saga_event(_step_completed(saga, steps[0]))

    row = await ProcessedIngestEvent.get(
        event_dedup_key=f"{saga.trace_id}:STEP_COMPLETED:{steps[0].span_id}"
    )
    assert row.created_at is not None
    assert (await SagaStepInstance.get(span_id=steps[1].span_id)).status == StepStatus.IN_PROGRESS


async def test_duplicate_delivery_keeps_transaction_usable_and_commits_hook_writes():
    hooks = _DedupAuditHooks()
    register_engine_hooks(hooks)
    saga, steps = await _running_saga()
    event = _step_completed(saga, steps[0])

    await process_saga_event(dict(event))
    await process_saga_event(dict(event))  # redelivery

    assert hooks.dedup_reasons == ["processed_ingest_claim"]
    # The hook's write ran on a healthy transaction and was committed with it.
    assert await OutboxEvent.filter(destination_topic=AUDIT_TOPIC).count() == 1
    # The duplicate changed nothing: step 1 dispatched exactly once.
    assert (
        await OutboxEvent.filter(
            destination_topic=TOPIC_WORKER_COMMANDS, step_span_id=steps[1].span_id
        ).count()
        == 1
    )


async def test_duplicate_delivery_is_one_statement_before_any_lock(sql_recorder):
    saga, steps = await _running_saga()
    event = _step_completed(saga, steps[0])
    await process_saga_event(dict(event))

    async with sql_recorder.recording():
        await process_saga_event(dict(event))

    kinds = [s.kind for s in sql_recorder.statements if s.kind not in ("BEGIN", "COMMIT")]
    # one conflict-tolerant INSERT (+ asyncpg's pool-release reset SELECT); no savepoint,
    # no ROLLBACK, and the saga row is never read or locked for a duplicate.
    assert sql_recorder.count("INSERT", "processed_ingest_events") == 1, sql_recorder.describe()
    assert "SAVEPOINT" not in kinds and "ROLLBACK" not in kinds, sql_recorder.describe()
    assert sql_recorder.rows_read("saga_instances") == 0, sql_recorder.describe()
    assert sql_recorder.count("COMMIT") == 1, sql_recorder.describe()


async def test_concurrent_duplicate_waits_for_first_and_is_deduplicated():
    """Two in-flight deliveries of one event: the second blocks on the first's uncommitted
    dedup row, then sees the conflict — the step is advanced exactly once."""
    hooks = _SlowTransitionHooks()
    register_engine_hooks(hooks)
    saga, steps = await _running_saga()
    event = _step_completed(saga, steps[0])

    await asyncio.gather(process_saga_event(dict(event)), process_saga_event(dict(event)))

    assert hooks.dedup_reasons == ["processed_ingest_claim"]
    assert await OutboxEvent.filter(destination_topic=AUDIT_TOPIC).count() == 1
    assert (await SagaStepInstance.get(span_id=steps[0].span_id)).status == StepStatus.COMPLETED
    assert (
        await OutboxEvent.filter(
            destination_topic=TOPIC_WORKER_COMMANDS, step_span_id=steps[1].span_id
        ).count()
        == 1
    )
