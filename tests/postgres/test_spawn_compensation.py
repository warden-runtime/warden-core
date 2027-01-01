"""Spawn-step compensation: the LIFO walk parks on a spawn until its children are terminal.

A parked spawn is recorded as an in-flight (``COMPENSATING``) undo row, like a worker undo
awaiting ``STEP_COMPENSATED``. A finishing child resumes that undo row (including when an
earlier spawn is the parked one and a later spawn has already finished compensating).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from common.models import (
    OutboxEvent,
    OutboxStatus,
    SagaChild,
    SagaDefinition,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.topics import TOPIC_WORKER_COMMANDS
from engine.api.saga_start import start_saga
from engine.logic import process_saga_event
from tests.factories import TEST_COMPENSATION_DEF
from tests.postgres.engine_harness import (
    STEP,
    FakeWorker,
    deploy_parent_child_definitions,
    ingest_pending_concurrently,
    pending,
    row_payload,
)

pytestmark = pytest.mark.postgres

_USE = {"use": STEP, "version": "1.0.0", "with": {}}


def _spawn(step_id: str) -> dict:
    return {
        "id": step_id,
        "name": step_id,
        "kind": "spawn_sagas",
        "spawn": {
            "saga_name": "conc-child",
            "saga_version": "1.0.0",
            "items_from": "$.steps.plan.output.data.items",
            "result_from": "$.steps.done.output.data",
            "max_children": 1,
            "input": {"payload": {"from": "$.item"}},
        },
    }


async def _start_parent(steps: list[dict], *, compensated: tuple[str, ...] = ()) -> str:
    """Deploy + start a parent whose ``plan`` emits one item; run it until ``last`` is in
    progress (spawned children started, their commands left pending). Steps listed in
    ``compensated`` get a worker compensation block."""
    await deploy_parent_child_definitions(children=1)
    body = {"kind": "saga", "name": "p", "namespace": "default", "version": "1.0.0"}
    await SagaDefinition.create(
        namespace="default", name="p", version="1.0.0", body={**body, "steps": steps}
    )
    parent = (await start_saga(namespace="default", name="p", version="1.0.0", input={})).trace_id
    for step_id in compensated:
        await SagaStepInstance.filter(saga_trace_id=parent, step_id=step_id).update(
            compensation_definition=TEST_COMPENSATION_DEF, call_sent_at=datetime.now(UTC)
        )
    worker = FakeWorker(lambda _span: {"data": {"ok": True, "items": [{"id": "i0"}]}})
    for _ in range(20):
        await ingest_pending_concurrently()
        last = await SagaStepInstance.get(saga_trace_id=parent, step_id="last")
        if last.status == StepStatus.IN_PROGRESS:
            break
        rows = [r for r in await pending(TOPIC_WORKER_COMMANDS) if r.saga_trace_id == parent]
        await OutboxEvent.filter(id__in=[r.id for r in rows]).update(status=OutboxStatus.COMPLETED)
        for row in rows:
            await worker.handle(row_payload(row))
    await ingest_pending_concurrently()  # children's SAGA_STARTED
    return parent


async def _fail_last(parent: str) -> None:
    last = await SagaStepInstance.get(saga_trace_id=parent, step_id="last")
    await process_saga_event(
        {
            "event_type": "STEP_FAILED",
            "saga_trace_id": parent,
            "namespace": "default",
            "step_span_id": last.span_id,
            "error_code": "TOOL_ERROR",
        }
    )


async def _finish_child_of(parent: str, spawn_step_id: str) -> None:
    link = await SagaChild.get(parent_trace_id=parent, spawn_step_id=spawn_step_id)
    command = await OutboxEvent.get(
        saga_trace_id=link.child_trace_id,
        destination_topic=TOPIC_WORKER_COMMANDS,
        status=OutboxStatus.PENDING,
    )
    await process_saga_event(
        {
            "event_type": "STEP_COMPLETED",
            "saga_trace_id": link.child_trace_id,
            "namespace": "default",
            "step_span_id": command.step_span_id,
            "output": {"data": {"ok": True}},
        }
    )


async def _undo_of(parent: str, step_id: str) -> SagaStepInstance | None:
    return await SagaStepInstance.get_or_none(
        saga_trace_id=parent, step_id=step_id, compensates_span_id__isnull=False
    )


async def _status(parent: str) -> SagaStatus:
    return (await SagaInstance.get(trace_id=parent)).status


async def test_walk_parked_on_an_earlier_spawn_resumes():
    """spawn_b finishes first; the walk parks on spawn_a; spawn_a's child resume completes the parent."""
    parent = await _start_parent(
        [{"id": "plan", **_USE}, _spawn("spawn_a"), _spawn("spawn_b"), {"id": "last", **_USE}]
    )
    await _fail_last(parent)
    await _finish_child_of(parent, "spawn_b")
    assert await _status(parent) == SagaStatus.COMPENSATING  # now waiting on spawn_a's child

    await _finish_child_of(parent, "spawn_a")

    assert await _status(parent) == SagaStatus.COMPENSATED
    for spawn_step in ("spawn_a", "spawn_b"):
        undo = await _undo_of(parent, spawn_step)
        assert undo.status == StepStatus.COMPENSATED
        assert undo.output_payload == {"data": {"awaited_children": True}}


async def test_a_parked_spawn_is_an_in_flight_undo_row():
    parent = await _start_parent(
        [{"id": "plan", **_USE}, _spawn("spawn_a"), _spawn("spawn_b"), {"id": "last", **_USE}]
    )
    await _fail_last(parent)
    parked_b = await _undo_of(parent, "spawn_b")
    assert parked_b.status == StepStatus.COMPENSATING and parked_b.output_payload is None
    assert await _undo_of(parent, "spawn_a") is None  # not reached yet

    await _finish_child_of(parent, "spawn_b")
    assert (await _undo_of(parent, "spawn_b")).status == StepStatus.COMPENSATED
    assert (await _undo_of(parent, "spawn_a")).status == StepStatus.COMPENSATING


async def test_spawn_with_terminal_children_is_compensated_in_passing():
    parent = await _start_parent(
        [{"id": "plan", **_USE}, _spawn("spawn_a"), {"id": "last", **_USE}]
    )
    await _finish_child_of(parent, "spawn_a")  # child done before the failure

    await _fail_last(parent)

    assert (await _undo_of(parent, "spawn_a")).status == StepStatus.COMPENSATED
    assert await _status(parent) == SagaStatus.COMPENSATED


async def test_child_finishing_does_not_overtake_a_worker_undo_in_flight():
    """LIFO: spawn_a (1), x (2, worker undo), spawn_b (3). With x's undo in flight, spawn_a's
    child finishing must not compensate spawn_a (or complete the saga) ahead of x."""
    parent = await _start_parent(
        [
            {"id": "plan", **_USE},
            _spawn("spawn_a"),
            {"id": "x", **_USE},
            _spawn("spawn_b"),
            {"id": "last", **_USE},
        ],
        compensated=("x",),
    )
    await _finish_child_of(parent, "spawn_b")
    await _fail_last(parent)  # spawn_b compensated in passing, x's undo dispatched
    undo_x = await _undo_of(parent, "x")
    assert undo_x.status == StepStatus.COMPENSATING

    await _finish_child_of(parent, "spawn_a")
    assert await _undo_of(parent, "spawn_a") is None  # the walk has not reached spawn_a
    assert await _status(parent) == SagaStatus.COMPENSATING

    await process_saga_event(
        {
            "event_type": "STEP_COMPENSATED",
            "saga_trace_id": parent,
            "namespace": "default",
            "step_span_id": undo_x.span_id,
            "output": {"data": {}},
        }
    )
    assert (await _undo_of(parent, "spawn_a")).status == StepStatus.COMPENSATED
    assert await _status(parent) == SagaStatus.COMPENSATED


@pytest.mark.parametrize("event_type", ["STEP_COMPENSATED", "COMPENSATION_FAILED"])
async def test_worker_results_cannot_complete_a_spawn_wait(event_type):
    """The parked spawn's undo row has no worker command; only its children complete it."""
    parent = await _start_parent(
        [{"id": "plan", **_USE}, _spawn("spawn_a"), {"id": "last", **_USE}]
    )
    await _fail_last(parent)
    parked = await _undo_of(parent, "spawn_a")

    result = {"output": {"data": {}}}
    if event_type == "COMPENSATION_FAILED":
        result = {"error_code": "UNDO_ERROR"}
    await process_saga_event(
        {
            "event_type": event_type,
            "saga_trace_id": parent,
            "namespace": "default",
            "step_span_id": parked.span_id,
            **result,
        }
    )

    assert (await _undo_of(parent, "spawn_a")).status == StepStatus.COMPENSATING
    assert await _status(parent) == SagaStatus.COMPENSATING
    await _finish_child_of(parent, "spawn_a")
    assert await _status(parent) == SagaStatus.COMPENSATED


async def test_operator_retry_compensation_rejects_a_spawn_wait():
    from engine.recovery import enqueue_compensation_retry
    from engine.recovery_errors import RecoveryConflictError

    parent = await _start_parent(
        [{"id": "plan", **_USE}, _spawn("spawn_a"), {"id": "last", **_USE}]
    )
    await _fail_last(parent)
    parked = await _undo_of(parent, "spawn_a")

    with pytest.raises(RecoveryConflictError, match="spawn_sagas"):
        await enqueue_compensation_retry(
            namespace="default", trace_id=parent, step_span_id=parked.span_id
        )
    assert (await _undo_of(parent, "spawn_a")).status == StepStatus.COMPENSATING


async def test_saga_parked_before_parks_were_recorded_still_resumes():
    """Upgrade path: parent COMPENSATING with no spawn undo row still resumes when the child finishes."""
    parent = await _start_parent(
        [{"id": "plan", **_USE}, _spawn("spawn_a"), {"id": "last", **_USE}]
    )
    await _fail_last(parent)
    await (await _undo_of(parent, "spawn_a")).delete()  # legacy parked state without undo row

    await _finish_child_of(parent, "spawn_a")

    assert (await _undo_of(parent, "spawn_a")).status == StepStatus.COMPENSATED
    assert await _status(parent) == SagaStatus.COMPENSATED
