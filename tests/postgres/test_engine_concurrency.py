"""The engine processes sagas concurrently and stays correct.

The engine consumer runs several ``process_saga_event`` calls at once (``ENGINE_MAX_IN_FLIGHT``).
Correctness rests on the saga-row lock taken first in every ingest transaction; these tests
exercise it on real Postgres with ``asyncio.gather``, deliberately *without* the consumer's
per-saga ordering, so same-saga races are hit head-on:

* many sagas advance in parallel to the right end state, each step dispatched exactly once;
* conflicting / duplicate events for one saga are applied once, without deadlock;
* child sagas finishing at the same time all wake one parent join, which completes exactly
  once (cross-saga locking: each child's transaction locks child → parent).

The last section runs the real engine consumer (``ENGINE_MAX_IN_FLIGHT`` > 1, per-saga FIFO from
the default messaging factory) against a fake worker consumer and checks that different sagas
really are ingested in parallel while each saga's events are never handled concurrently.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter, defaultdict

import pytest
from common.config import get_settings
from common.models import (
    OutboxEvent,
    OutboxStatus,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.plugins.registry import get_registry
from common.topics import TOPIC_ORCHESTRATOR_EVENTS, TOPIC_WORKER_COMMANDS
from engine.api.saga_start import start_saga
from engine.logic import process_saga_event
from tests.postgres.engine_harness import (
    TERMINAL,
    FakeWorker,
    deploy_parent_child_definitions,
    ingest_pending_concurrently,
    parent_child_outputs,
    start_linear_sagas,
)

pytestmark = pytest.mark.postgres


def _event(saga, event_type: str, step=None, **extra) -> dict:
    ev = {"event_type": event_type, "saga_trace_id": saga.trace_id, "namespace": saga.namespace}
    if step is not None:
        ev["step_span_id"] = step.span_id
    return {**ev, **extra}


async def _run_to_quiescence(worker: FakeWorker, *, max_rounds: int = 50) -> None:
    """Alternate concurrent engine ingest and worker replies until nothing is pending."""
    for _ in range(max_rounds):
        ingested = await ingest_pending_concurrently()
        answered = await worker.answer_pending()
        if not ingested and not answered:
            return
    raise AssertionError("engine/worker loop did not quiesce")


async def _commands_per_step(trace_ids: list[str]) -> Counter[str]:
    rows = await OutboxEvent.filter(
        destination_topic=TOPIC_WORKER_COMMANDS, saga_trace_id__in=trace_ids
    ).values_list("step_span_id", flat=True)
    return Counter(rows)


async def test_many_sagas_advance_concurrently_to_completion():
    sagas = await start_linear_sagas(12, steps=3)
    worker = FakeWorker()

    await _run_to_quiescence(worker)

    trace_ids = [s.trace_id for s in sagas]
    statuses = await SagaInstance.filter(trace_id__in=trace_ids).values_list("status", flat=True)
    assert set(statuses) == {SagaStatus.COMPLETED}
    steps = await SagaStepInstance.filter(saga_trace_id__in=trace_ids)
    assert len(steps) == 36
    assert {s.status for s in steps} == {StepStatus.COMPLETED}
    # every step got exactly one worker command
    assert set((await _commands_per_step(trace_ids)).values()) == {1}


async def test_conflicting_results_for_one_step_are_applied_once():
    """STEP_COMPLETED and STEP_FAILED for the same step race: one wins, the other is ignored."""
    for _ in range(5):
        saga, steps = await _started_saga(steps=3)
        results = await asyncio.gather(
            process_saga_event(
                _event(saga, "STEP_COMPLETED", steps[0], output={"data": {"ok": True}})
            ),
            process_saga_event(
                _event(saga, "STEP_FAILED", steps[0], error_details={"code": "TOOL_ERROR"})
            ),
            return_exceptions=True,
        )
        assert [r for r in results if isinstance(r, BaseException)] == []

        first = await SagaStepInstance.get(span_id=steps[0].span_id)
        second = await SagaStepInstance.get(span_id=steps[1].span_id)
        saga_now = await SagaInstance.get(trace_id=saga.trace_id)
        if first.status == StepStatus.COMPLETED:
            # completion won: the late failure is ignored, next step dispatched exactly once
            assert saga_now.status == SagaStatus.RUNNING
            assert second.status == StepStatus.IN_PROGRESS
            assert (await _commands_per_step([saga.trace_id]))[second.span_id] == 1
        else:
            # failure won on the first step: nothing to undo, saga failed, nothing dispatched
            assert first.status == StepStatus.FAILED
            assert saga_now.status == SagaStatus.FAILED
            assert second.status == StepStatus.SKIPPED
            assert (await _commands_per_step([saga.trace_id]))[second.span_id] == 0


async def test_duplicate_deliveries_of_one_event_are_applied_once():
    saga, steps = await _started_saga(steps=3)
    completed = _event(saga, "STEP_COMPLETED", steps[0], output={"data": {"ok": True}})

    await asyncio.gather(*(process_saga_event(dict(completed)) for _ in range(6)))

    assert (await SagaStepInstance.get(span_id=steps[0].span_id)).status == StepStatus.COMPLETED
    commands = await _commands_per_step([saga.trace_id])
    assert commands[steps[1].span_id] == 1
    assert (await SagaStepInstance.get(span_id=steps[2].span_id)).status == StepStatus.PENDING


@pytest.mark.parametrize("children", [2, 6])
async def test_children_finishing_together_complete_the_parent_join_once(children):
    await deploy_parent_child_definitions(children=children)
    parent_id = (
        await start_saga(namespace="default", name="conc-parent", version="1.0.0", input={})
    ).trace_id
    worker = FakeWorker(parent_child_outputs(children))

    await _run_to_quiescence(worker)

    parent = await SagaInstance.get(trace_id=parent_id)
    assert parent.status == SagaStatus.COMPLETED, parent.status
    child_statuses = await SagaInstance.filter(parent_trace_id=parent_id).values_list(
        "status", flat=True
    )
    assert len(child_statuses) == children
    assert set(child_statuses) == {SagaStatus.COMPLETED}
    join = await SagaStepInstance.get(saga_trace_id=parent_id, step_id="await_children")
    assert join.status == StepStatus.COMPLETED
    summary = join.output_payload["data"]["summary"]
    assert summary == {"total": children, "succeeded": children, "failed": 0}
    # the join completed exactly once: exactly one SAGA_COMPLETED for the parent
    parent_done = await OutboxEvent.filter(
        saga_trace_id=parent_id, event_type="SAGA_COMPLETED"
    ).count()
    assert parent_done == 1


async def _started_saga(*, steps: int):
    """A RUNNING saga whose first step has been dispatched (IN_PROGRESS)."""
    (saga,) = await start_linear_sagas(1, steps=steps)
    await ingest_pending_concurrently()
    rows = await SagaStepInstance.filter(saga_trace_id=saga.trace_id).order_by("forward_seq")
    assert rows[0].status == StepStatus.IN_PROGRESS
    return saga, rows


async def test_late_step_failed_after_completion_is_ignored():
    """A late STEP_FAILED for an already-COMPLETED step is ignored (next step may already be dispatched)."""
    saga, steps = await _started_saga(steps=3)
    await process_saga_event(
        _event(saga, "STEP_COMPLETED", steps[0], output={"data": {"ok": True}})
    )
    await process_saga_event(
        _event(saga, "STEP_FAILED", steps[0], error_details={"code": "TOOL_ERROR"})
    )

    assert (await SagaStepInstance.get(span_id=steps[0].span_id)).status == StepStatus.COMPLETED
    assert (await SagaStepInstance.get(span_id=steps[1].span_id)).status == StepStatus.IN_PROGRESS
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.RUNNING


# --- the real engine consumer, concurrently ------------------------------------------------


class _EngineProbe:
    """Wraps ``process_saga_event``: records global and per-saga handler concurrency."""

    def __init__(self) -> None:
        self.active = 0
        self.peak = 0
        self.active_by_saga: dict[str, int] = defaultdict(int)
        self.peak_by_saga: dict[str, int] = defaultdict(int)

    async def handle(self, payload: dict) -> None:
        saga = payload["saga_trace_id"]
        self.active += 1
        self.active_by_saga[saga] += 1
        self.peak = max(self.peak, self.active)
        self.peak_by_saga[saga] = max(self.peak_by_saga[saga], self.active_by_saga[saga])
        try:
            await asyncio.sleep(0.01)  # widen the window so overlap is observable
            await process_saga_event(payload)
        finally:
            self.active -= 1
            self.active_by_saga[saga] -= 1


@contextlib.asynccontextmanager
async def _engine_and_worker(monkeypatch, probe: _EngineProbe, worker: FakeWorker):
    settings = get_settings()
    monkeypatch.setattr(settings, "outbox_poll_interval_s", 0.05)
    monkeypatch.setattr(settings, "outbox_wake_enabled", False)
    messaging = get_registry().messaging
    engine = messaging.create_consumer(
        TOPIC_ORCHESTRATOR_EVENTS,
        "engine_consumer_group",
        probe.handle,
        max_in_flight=settings.engine_max_in_flight,
    )
    assert engine._per_saga_fifo, "engine topic must be consumed in per-saga order"
    workers = messaging.create_consumer(
        TOPIC_WORKER_COMMANDS, "workers_consumer_group", worker.handle, max_in_flight=4
    )
    tasks = [asyncio.create_task(engine.start()), asyncio.create_task(workers.start())]
    try:
        yield
    finally:
        await engine.stop()
        await workers.stop()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)


async def _wait_for_terminal(trace_ids: list[str], *, within: float = 60.0) -> None:
    """Wait until every saga is terminal and the engine has drained its own notifications."""

    async def settled() -> bool:
        statuses = await SagaInstance.filter(trace_id__in=trace_ids).values_list(
            "status", flat=True
        )
        if len(statuses) != len(trace_ids) or not set(statuses) <= TERMINAL:
            return False
        return not await OutboxEvent.filter(
            status__in=[OutboxStatus.PENDING, OutboxStatus.IN_PROGRESS]
        ).exists()

    try:
        async with asyncio.timeout(within):
            while not await settled():  # noqa: ASYNC110 — polls DB state, no in-process event
                await asyncio.sleep(0.05)
    except TimeoutError:
        statuses = await SagaInstance.filter(trace_id__in=trace_ids).values_list(
            "status", flat=True
        )
        raise AssertionError(f"sagas not settled in {within}s: {Counter(statuses)}") from None


async def test_engine_max_in_flight_default_allows_concurrency():
    assert get_settings().engine_max_in_flight > 1


async def test_engine_consumer_ingests_many_sagas_concurrently(monkeypatch):
    sagas = await start_linear_sagas(16, steps=3)
    trace_ids = [s.trace_id for s in sagas]
    probe, worker = _EngineProbe(), FakeWorker()

    async with _engine_and_worker(monkeypatch, probe, worker):
        await _wait_for_terminal(trace_ids)

    statuses = await SagaInstance.filter(trace_id__in=trace_ids).values_list("status", flat=True)
    assert set(statuses) == {SagaStatus.COMPLETED}
    assert set((await _commands_per_step(trace_ids)).values()) == {1}
    assert await OutboxEvent.filter(status=OutboxStatus.FAILED).count() == 0
    # different sagas were ingested in parallel, bounded by ENGINE_MAX_IN_FLIGHT ...
    assert 1 < probe.peak <= get_settings().engine_max_in_flight
    # ... but never two events of the same saga at once
    assert max(probe.peak_by_saga.values()) == 1


async def test_engine_consumer_runs_parent_and_children_concurrently(monkeypatch):
    children = 6
    await deploy_parent_child_definitions(children=children)
    parent_id = (
        await start_saga(namespace="default", name="conc-parent", version="1.0.0", input={})
    ).trace_id
    probe, worker = _EngineProbe(), FakeWorker(parent_child_outputs(children))

    async with _engine_and_worker(monkeypatch, probe, worker):
        await _wait_for_terminal([parent_id])

    assert (await SagaInstance.get(trace_id=parent_id)).status == SagaStatus.COMPLETED
    child_statuses = await SagaInstance.filter(parent_trace_id=parent_id).values_list(
        "status", flat=True
    )
    assert sorted(child_statuses) == [SagaStatus.COMPLETED] * children
    join = await SagaStepInstance.get(saga_trace_id=parent_id, step_id="await_children")
    assert join.output_payload["data"]["summary"] == {
        "total": children,
        "succeeded": children,
        "failed": 0,
    }
    assert (
        await OutboxEvent.filter(saga_trace_id=parent_id, event_type="SAGA_COMPLETED").count() == 1
    )
    assert await OutboxEvent.filter(status=OutboxStatus.FAILED).count() == 0
    assert probe.peak > 1  # children were ingested in parallel
    assert max(probe.peak_by_saga.values()) == 1
