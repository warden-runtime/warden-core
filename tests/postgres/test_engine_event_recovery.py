"""A finished step's result survives engine ingest failures.

Transient database errors are retried (never ``FAILED``), and operator retry replays a stored
result whose ingest failed instead of running the step's side effects again.
"""

from __future__ import annotations

import asyncio
import uuid

import asyncpg
import pytest
from common.contracts import StepCompensatedEvent
from common.messaging import postgres as pg
from common.messaging.postgres import PostgresQueueConsumer, is_transient_db_error
from common.models import (
    EventType,
    OutboxEvent,
    OutboxStatus,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.outbox import emit_saga_event
from common.plugins.registry import get_registry
from common.topics import TOPIC_ORCHESTRATOR_EVENTS, TOPIC_WORKER_COMMANDS
from engine import logic as engine_logic
from engine.logic import process_saga_event
from engine.recovery import enqueue_compensation_retry, enqueue_step_retry
from tests.factories import create_saga_with_steps
from tests.postgres.engine_harness import (
    FakeWorker,
    ingest_pending_concurrently,
    start_linear_sagas,
)
from tortoise.exceptions import IntegrityError, OperationalError

pytestmark = pytest.mark.postgres


@pytest.fixture
def fast_retries(monkeypatch):
    monkeypatch.setattr(pg, "TRANSIENT_RETRY_DELAYS_S", (0.01, 0.01, 0.01))


def _consumer(handler, *, topic=TOPIC_ORCHESTRATOR_EVENTS) -> PostgresQueueConsumer:
    return get_registry().messaging.create_consumer(topic, "g", handler, max_in_flight=1)


async def _run_once(consumer: PostgresQueueConsumer) -> None:
    assert await consumer._poll_and_dispatch() == 1
    await consumer._drain_in_flight()


async def _saga_with_result_waiting() -> tuple[SagaInstance, SagaStepInstance, OutboxEvent]:
    """One-step saga whose worker finished; its STEP_COMPLETED is PENDING on engine-events."""
    (saga,) = await start_linear_sagas(1, steps=1)
    await ingest_pending_concurrently()
    assert await FakeWorker().answer_pending() == 1
    step = await SagaStepInstance.get(saga_trace_id=saga.trace_id)
    row = await OutboxEvent.get(event_type=EventType.STEP_COMPLETED.value)
    assert step.status == StepStatus.IN_PROGRESS
    return saga, step, row


async def _command_count() -> int:
    return await OutboxEvent.filter(destination_topic=TOPIC_WORKER_COMMANDS).count()


@pytest.mark.parametrize(
    ("exc", "transient"),
    [
        (asyncpg.DeadlockDetectedError("x"), True),
        (asyncpg.SerializationError("x"), True),
        (asyncpg.ConnectionDoesNotExistError("x"), True),
        (asyncpg.TooManyConnectionsError("x"), True),
        (asyncpg.CannotConnectNowError("x"), True),
        (asyncpg.InterfaceError("connection is closed"), True),
        (ConnectionRefusedError(), True),
        (asyncpg.exceptions.DataError("bad argument"), False),
        (asyncpg.UniqueViolationError("x"), False),
        (OperationalError("bad sql"), False),
        (IntegrityError("x"), False),
        (ValueError("x"), False),
        (KeyError("x"), False),
    ],
)
async def test_transient_error_classification(exc, transient):
    assert is_transient_db_error(exc) is transient


async def test_result_survives_losing_the_connection_mid_ingest(fast_retries, monkeypatch):
    """Kill the real backend after the event's transaction did its work, before commit."""
    saga, _, row = await _saga_with_result_waiting()
    real_flush = engine_logic.flush_staged
    kills = 0

    async def flush_then_die(*args, conn, **kwargs):
        nonlocal kills
        result = await real_flush(*args, conn=conn, **kwargs)
        if not kills:
            kills += 1
            await conn.execute_query("SELECT pg_terminate_backend(pg_backend_pid())")
        return result

    monkeypatch.setattr(engine_logic, "flush_staged", flush_then_die)

    await _run_once(_consumer(process_saga_event))

    assert kills == 1
    await row.refresh_from_db()
    assert row.status == OutboxStatus.COMPLETED
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPLETED


async def test_rerun_after_commit_does_not_apply_the_event_twice(fast_retries):
    """Ingest committed but the connection died before the row was marked: the rerun is a no-op."""
    saga, _, row = await _saga_with_result_waiting()
    calls = 0

    async def handler(payload: dict) -> None:
        nonlocal calls
        calls += 1
        await process_saga_event(payload)
        if calls == 1:
            raise asyncpg.ConnectionDoesNotExistError("lost after commit")

    await _run_once(_consumer(handler))

    assert calls == 2
    await row.refresh_from_db()
    assert row.status == OutboxStatus.COMPLETED
    assert (
        await OutboxEvent.filter(saga_trace_id=saga.trace_id, event_type="SAGA_COMPLETED").count()
        == 1
    )


async def test_persistent_transient_error_leaves_the_row_for_reap(fast_retries):
    _, _, row = await _saga_with_result_waiting()
    calls = 0

    async def handler(_payload: dict) -> None:
        nonlocal calls
        calls += 1
        raise asyncpg.DeadlockDetectedError("deadlock")

    await _run_once(_consumer(handler))

    assert calls == 4  # first attempt + three retries
    await row.refresh_from_db()
    assert row.status == OutboxStatus.IN_PROGRESS


async def test_shutdown_during_backoff_releases_the_row(monkeypatch):
    monkeypatch.setattr(pg, "TRANSIENT_RETRY_DELAYS_S", (60.0,))
    _, _, row = await _saga_with_result_waiting()
    failed = asyncio.Event()

    async def handler(_payload: dict) -> None:
        failed.set()
        raise asyncpg.DeadlockDetectedError("deadlock")

    consumer = _consumer(handler)
    assert await consumer._poll_and_dispatch() == 1
    await asyncio.wait_for(failed.wait(), timeout=5)
    await consumer.stop()
    await asyncio.wait_for(consumer._drain_in_flight(), timeout=5)

    await row.refresh_from_db()
    assert row.status == OutboxStatus.PENDING


async def test_other_errors_still_fail_without_retry(fast_retries):
    _, _, row = await _saga_with_result_waiting()
    calls = 0

    async def handler(_payload: dict) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("bug")

    await _run_once(_consumer(handler))

    assert calls == 1
    await row.refresh_from_db()
    assert row.status == OutboxStatus.FAILED


async def test_worker_commands_are_never_rerun_on_transient_errors(fast_retries):
    await start_linear_sagas(1, steps=1)
    await ingest_pending_concurrently()
    calls = 0

    async def handler(_payload: dict) -> None:
        nonlocal calls
        calls += 1
        raise asyncpg.DeadlockDetectedError("deadlock")

    await _run_once(_consumer(handler, topic=TOPIC_WORKER_COMMANDS))
    assert calls == 1


async def test_retry_step_replays_the_stored_result():
    saga, step, row = await _saga_with_result_waiting()
    await OutboxEvent.filter(id=row.id).update(status=OutboxStatus.FAILED)
    commands = await _command_count()

    result = await enqueue_step_retry(
        namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=step.span_id
    )

    assert result["status"] == "requeued"
    assert await _command_count() == commands  # the step was not dispatched again
    await _run_once(_consumer(process_saga_event))
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPLETED


async def test_retry_step_force_reruns_instead_of_replaying():
    saga, step, row = await _saga_with_result_waiting()
    await OutboxEvent.filter(id=row.id).update(status=OutboxStatus.FAILED)
    commands = await _command_count()

    result = await enqueue_step_retry(
        namespace=saga.namespace,
        trace_id=saga.trace_id,
        step_span_id=step.span_id,
        force=True,
        allow_destructive=True,
    )

    assert result["status"] == "scheduled"
    assert await _command_count() == commands + 1
    assert not await OutboxEvent.filter(id=row.id).exists()


async def test_retry_compensation_replays_the_stored_result():
    saga, steps = await create_saga_with_steps(step_count=1, status=SagaStatus.COMPENSATING)
    forward = steps[0]
    await SagaStepInstance.filter(span_id=forward.span_id).update(status=StepStatus.COMPLETED)
    undo = await SagaStepInstance.create(
        span_id=uuid.uuid4().hex[:16],
        compensates_span_id=forward.span_id,
        saga_trace_id=saga.trace_id,
        namespace=saga.namespace,
        saga=saga,
        step_id=forward.step_id,
        step_name=forward.step_name,
        order_index=forward.order_index,
        idempotency_key=f"comp-{saga.trace_id}",
        status=StepStatus.COMPENSATING,
        worker="w",
        worker_version="1.0.0",
        step_kind="commit",
        timeout_seconds=300,
    )
    await emit_saga_event(
        topic=TOPIC_ORCHESTRATOR_EVENTS,
        event_type=EventType.STEP_COMPENSATED.value,
        payload_schema=StepCompensatedEvent(
            namespace=saga.namespace,
            saga_trace_id=saga.trace_id,
            step_span_id=undo.span_id,
            output={"data": {"ok": True}},
        ),
    )
    await OutboxEvent.filter(event_type=EventType.STEP_COMPENSATED.value).update(
        status=OutboxStatus.FAILED
    )

    result = await enqueue_compensation_retry(
        namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=undo.span_id
    )

    assert result["status"] == "requeued"
    assert await _command_count() == 0
    await _run_once(_consumer(process_saga_event))
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPENSATED
