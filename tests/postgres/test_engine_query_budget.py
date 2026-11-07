"""Query-budget tests for the engine ingest hot path (``engine.logic.process_saga_event``).

Deterministic performance guards: instead of timing, assert how many rows the engine reads
or locks per event. Each test encodes an invariant that must hold regardless of saga size,
so an accidental O(N)-per-event regression fails CI.
"""

from __future__ import annotations

import pytest
from common.models import OutboxEvent, SagaInstance, SagaStatus, SagaStepInstance, StepStatus
from engine.logic import process_saga_event
from tests.factories import create_saga_with_steps

pytestmark = pytest.mark.postgres

STEP_TABLE = "saga_step_instances"
SAGA_SIZES = (3, 30)  # invariants must hold for small and large sagas alike


async def _saga(n: int, *, saga_status: SagaStatus, step_status):
    saga, steps = await create_saga_with_steps(step_count=n, status=saga_status)
    for i, step in enumerate(steps):
        step.status = step_status(i)
        await step.save(update_fields=["status"])
    return saga, steps


@pytest.mark.parametrize("n_steps", SAGA_SIZES)
async def test_step_completed_never_reads_step_rows_unlocked(sql_recorder, n_steps):
    """Completing a step must not bulk-load the saga's step rows (unused prefetch, issue #1).

    Every step row the handler needs is read under ``SELECT … FOR UPDATE``; an unlocked read
    of ``saga_step_instances`` on this path means rows are loaded for nothing.
    """
    saga, steps = await _saga(
        n_steps,
        saga_status=SagaStatus.RUNNING,
        step_status=lambda i: StepStatus.IN_PROGRESS if i == 0 else StepStatus.PENDING,
    )

    async with sql_recorder.recording():
        await process_saga_event(
            {
                "event_type": "STEP_COMPLETED",
                "saga_trace_id": saga.trace_id,
                "namespace": saga.namespace,
                "step_span_id": steps[0].span_id,
                "output": {"data": {"ok": True}},
            }
        )

    assert sql_recorder.rows_read(STEP_TABLE, locked=False) == 0, sql_recorder.describe()
    # behaviour unchanged: step 0 completed, step 1 dispatched
    assert (await SagaStepInstance.get(span_id=steps[0].span_id)).status == StepStatus.COMPLETED
    assert (await SagaStepInstance.get(span_id=steps[1].span_id)).status == StepStatus.IN_PROGRESS


@pytest.mark.parametrize("n_steps", SAGA_SIZES)
async def test_terminal_reingest_reads_no_step_rows(sql_recorder, n_steps):
    """The engine re-ingests its own SAGA_COMPLETED; for a COMPLETED saga it is a no-op and
    must not read any step rows, however large the saga is."""
    saga, _ = await _saga(
        n_steps,
        saga_status=SagaStatus.COMPLETED,
        step_status=lambda _i: StepStatus.COMPLETED,
    )

    async with sql_recorder.recording():
        await process_saga_event(
            {
                "event_type": "SAGA_COMPLETED",
                "saga_trace_id": saga.trace_id,
                "namespace": saga.namespace,
            }
        )

    assert sql_recorder.rows_read(STEP_TABLE) == 0, sql_recorder.describe()
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPLETED
    assert await OutboxEvent.filter(saga_trace_id=saga.trace_id).count() == 0


def _step_completed(saga, step) -> dict:
    return {
        "event_type": "STEP_COMPLETED",
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        "step_span_id": step.span_id,
        "output": {"data": {"ok": True}},
    }


@pytest.mark.parametrize("n_steps", SAGA_SIZES)
async def test_step_completed_step_rows_independent_of_saga_size(sql_recorder, n_steps):
    """Scheduling the next step must read/lock only the rows it needs (issue #2): the completed
    step and the next candidate — not every remaining forward row of the saga."""
    saga, steps = await _saga(
        n_steps,
        saga_status=SagaStatus.RUNNING,
        step_status=lambda i: StepStatus.IN_PROGRESS if i == 0 else StepStatus.PENDING,
    )

    async with sql_recorder.recording():
        await process_saga_event(_step_completed(saga, steps[0]))

    assert sql_recorder.rows_read(STEP_TABLE) <= 2, sql_recorder.describe()
    assert sql_recorder.rows_read(STEP_TABLE, locked=True) <= 2, sql_recorder.describe()
    assert (await SagaStepInstance.get(span_id=steps[1].span_id)).status == StepStatus.IN_PROGRESS


async def test_when_skipped_steps_cost_only_the_skipped_rows(sql_recorder):
    """Steps skipped by ``when.cel`` are visited one by one; the rest of the saga is not read."""
    n_steps, skipped = 30, 3
    saga, steps = await _saga(
        n_steps,
        saga_status=SagaStatus.RUNNING,
        step_status=lambda i: StepStatus.IN_PROGRESS if i == 0 else StepStatus.PENDING,
    )
    for step in steps[1 : 1 + skipped]:
        step.when_cel = "false"
        await step.save(update_fields=["when_cel"])

    async with sql_recorder.recording():
        await process_saga_event(_step_completed(saga, steps[0]))

    # completed step + each skipped candidate + the step that gets dispatched
    assert sql_recorder.rows_read(STEP_TABLE) <= 2 + skipped, sql_recorder.describe()
    for step in steps[1 : 1 + skipped]:
        assert (await SagaStepInstance.get(span_id=step.span_id)).status == StepStatus.SKIPPED
    dispatched = await SagaStepInstance.get(span_id=steps[1 + skipped].span_id)
    assert dispatched.status == StepStatus.IN_PROGRESS
    assert (
        await SagaStepInstance.get(span_id=steps[2 + skipped].span_id)
    ).status == StepStatus.PENDING


async def test_step_completed_loads_each_step_row_once(sql_recorder):
    """The row chosen for dispatch is handed to ``trigger_step``, not fetched again."""
    saga, steps = await _saga(
        5,
        saga_status=SagaStatus.RUNNING,
        step_status=lambda i: StepStatus.IN_PROGRESS if i == 0 else StepStatus.PENDING,
    )

    async with sql_recorder.recording():
        await process_saga_event(_step_completed(saga, steps[0]))

    assert sql_recorder.rows_read_more_than_once(STEP_TABLE) == {}, sql_recorder.describe()


async def test_human_retry_loads_the_held_step_once(sql_recorder):
    """HUMAN_RETRY locks the held step, then re-dispatches it without fetching it again."""
    saga, steps = await _saga(
        5,
        saga_status=SagaStatus.RUNNING,
        step_status=lambda i: StepStatus.IN_PROGRESS if i == 0 else StepStatus.PENDING,
    )
    steps[0].hitl_required = True
    await steps[0].save(update_fields=["hitl_required"])
    await process_saga_event(_step_completed(saga, steps[0]))  # enters AWAITING_HUMAN
    assert (
        await SagaStepInstance.get(span_id=steps[0].span_id)
    ).status == StepStatus.AWAITING_HUMAN

    async with sql_recorder.recording():
        await process_saga_event(
            {
                "event_type": "HUMAN_RETRY",
                "saga_trace_id": saga.trace_id,
                "namespace": saga.namespace,
                "step_span_id": steps[0].span_id,
            }
        )

    assert sql_recorder.rows_read_more_than_once(STEP_TABLE) == {}, sql_recorder.describe()
    retried = await SagaStepInstance.get(span_id=steps[0].span_id)
    assert retried.status == StepStatus.IN_PROGRESS
    assert retried.hitl_retry_count == 1


# Columns frozen when a saga starts: they never change while it runs, so rewriting them on a
# status change is pure write amplification (issue #3: full-row ``save()``).
FROZEN_STEP_COLUMNS = {
    "prompt_definition", "skills_definition", "policy_definition", "input_ports", "tools_allow",
    "tools_bind", "resources_allow", "skills_allow", "parameters_spec", "output_schema",
    "compensation_definition", "facts_extractors", "when_cel", "prompt_ref", "step_kind",
    "worker", "worker_version", "step_id", "step_name", "forward_seq", "order_index",
}  # fmt: skip
FROZEN_SAGA_COLUMNS = {
    "frozen_steps", "loop_definitions", "definition_id", "definition_name", "definition_version",
}  # fmt: skip


async def test_forward_and_compensation_updates_never_rewrite_frozen_columns(sql_recorder):
    """STEP_COMPLETED, STEP_FAILED (→ undo scheduled) and STEP_COMPENSATED (→ COMPENSATED)
    only write the columns they change — never the frozen prompt/definition columns."""
    from tests.factories import TEST_COMPENSATION_DEF

    saga, steps = await _saga(
        4,
        saga_status=SagaStatus.RUNNING,
        step_status=lambda i: StepStatus.IN_PROGRESS if i == 0 else StepStatus.PENDING,
    )
    steps[0].compensation_definition = TEST_COMPENSATION_DEF
    await steps[0].save(update_fields=["compensation_definition"])

    async with sql_recorder.recording():
        await process_saga_event(_step_completed(saga, steps[0]))  # step 0 done, step 1 dispatched
        await process_saga_event(
            {
                "event_type": "STEP_FAILED",
                "saga_trace_id": saga.trace_id,
                "namespace": saga.namespace,
                "step_span_id": steps[1].span_id,
                "error_details": {"code": "TOOL_ERROR"},
            }
        )
        undo = await SagaStepInstance.get(
            saga_trace_id=saga.trace_id, compensates_span_id=steps[0].span_id
        )
        await process_saga_event(
            {
                "event_type": "STEP_COMPENSATED",
                "saga_trace_id": saga.trace_id,
                "namespace": saga.namespace,
                "step_span_id": undo.span_id,
                "output": {"data": {"undone": True}},
            }
        )

    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPENSATED
    assert sql_recorder.columns_updated(STEP_TABLE) & FROZEN_STEP_COLUMNS == set()
    assert sql_recorder.columns_updated("saga_instances") & FROZEN_SAGA_COLUMNS == set()
