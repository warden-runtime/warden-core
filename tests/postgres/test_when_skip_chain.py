"""Steps skipped by ``when.cel`` use batched reads and one bulk UPDATE.

Scheduling locks the next forward row alone when it runs. After a skip, the rest of that
run — up to and including the next step without ``when.cel`` — is read in one query, and
skipped rows are written in one UPDATE. Hooks still fire per skipped step, in order, after
the rows are persisted.
"""

from __future__ import annotations

import pytest
from common.models import SagaInstance, SagaStatus, SagaStepInstance, StepStatus
from common.plugins import register_engine_hooks
from common.plugins.noop import NoOpEngineLifecycleHooks
from engine.logic import process_saga_event
from tests.factories import create_saga_with_steps

pytestmark = pytest.mark.postgres

STEP_TABLE = "saga_step_instances"


async def _saga(n: int, *, when: dict[int, str]):
    """Step 0 IN_PROGRESS, the rest PENDING; ``when`` maps step index → ``when_cel``."""
    saga, steps = await create_saga_with_steps(step_count=n, status=SagaStatus.RUNNING)
    for i, step in enumerate(steps):
        step.status = StepStatus.IN_PROGRESS if i == 0 else StepStatus.PENDING
        step.when_cel = when.get(i)
        await step.save(update_fields=["status", "when_cel"])
    return saga, steps


def _complete_first(saga, steps) -> dict:
    return {
        "event_type": "STEP_COMPLETED",
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        "step_span_id": steps[0].span_id,
        "output": {"data": {"ok": True}},
    }


async def _statuses(steps) -> list[StepStatus]:
    rows = {
        r.span_id: r.status
        for r in await SagaStepInstance.filter(span_id__in=[s.span_id for s in steps])
    }
    return [rows[s.span_id] for s in steps]


@pytest.mark.parametrize("skipped", [1, 2, 6])
async def test_skip_chain_cost_is_independent_of_its_length(sql_recorder, skipped):
    n = skipped + 3  # completed step, the skipped run, the dispatched step, one more
    saga, steps = await _saga(n, when=dict.fromkeys(range(1, skipped + 1), "false"))

    async with sql_recorder.recording():
        await process_saga_event(_complete_first(saga, steps))

    # completed step + first candidate + rest of the run (one query)
    assert sql_recorder.count("SELECT", STEP_TABLE) == 3, sql_recorder.describe()
    # completed step + all skipped rows (one statement) + dispatched step
    assert sql_recorder.count("UPDATE", STEP_TABLE) == 3, sql_recorder.describe()
    expected = [StepStatus.COMPLETED]
    expected += [StepStatus.SKIPPED] * skipped + [StepStatus.IN_PROGRESS, StepStatus.PENDING]
    assert await _statuses(steps) == expected


async def test_a_step_that_runs_costs_one_query(sql_recorder):
    saga, steps = await _saga(4, when={1: "true"})

    async with sql_recorder.recording():
        await process_saga_event(_complete_first(saga, steps))

    assert sql_recorder.count("SELECT", STEP_TABLE) == 2, sql_recorder.describe()
    assert (await _statuses(steps))[1] == StepStatus.IN_PROGRESS


async def test_rows_past_the_next_unconditional_step_are_not_read(sql_recorder):
    saga, steps = await _saga(6, when={1: "false", 2: "false"})  # 3 is unconditional

    async with sql_recorder.recording():
        await process_saga_event(_complete_first(saga, steps))

    read = {sid for s in sql_recorder.statements if s.table == STEP_TABLE for sid in s.span_ids}
    assert read == {steps[i].span_id for i in range(4)}, sql_recorder.describe()
    assert (await _statuses(steps))[3] == StepStatus.IN_PROGRESS


async def test_a_condition_that_runs_ends_the_run_early():
    """A conditional step that runs stops the walk; later conditional rows stay PENDING."""
    saga, steps = await _saga(6, when={1: "false", 2: "true", 3: "false", 4: "false"})

    await process_saga_event(_complete_first(saga, steps))

    assert await _statuses(steps) == [
        StepStatus.COMPLETED,
        StepStatus.SKIPPED,
        StepStatus.IN_PROGRESS,
        StepStatus.PENDING,
        StepStatus.PENDING,
        StepStatus.PENDING,
    ]


async def test_long_runs_are_read_in_bounded_batches(sql_recorder, monkeypatch):
    import engine.logic

    monkeypatch.setattr(engine.logic, "_FORWARD_RUN_LIMIT", 2)
    saga, steps = await _saga(8, when=dict.fromkeys(range(1, 6), "false"))

    async with sql_recorder.recording():
        await process_saga_event(_complete_first(saga, steps))

    # completed + first candidate + ceil(5 remaining rows of the run / 2)
    assert sql_recorder.count("SELECT", STEP_TABLE) == 5, sql_recorder.describe()
    expected = [StepStatus.COMPLETED] + [StepStatus.SKIPPED] * 5
    assert await _statuses(steps) == [*expected, StepStatus.IN_PROGRESS, StepStatus.PENDING]


class _SkipObserver(NoOpEngineLifecycleHooks):
    def __init__(self) -> None:
        self.skipped: list[tuple[str, str]] = []  # (span_id, status in the DB at hook time)
        self.summaries: list[tuple[str, int]] = []

    async def on_step_transition(self, **kwargs):
        if kwargs.get("to_status") != StepStatus.SKIPPED.value:
            return
        step, conn = kwargs["step"], kwargs["conn"]
        rows = await conn.execute_query_dict(
            f"SELECT status FROM {STEP_TABLE} WHERE span_id = $1", [step.span_id]
        )
        self.skipped.append((step.span_id, rows[0]["status"]))

    async def on_steps_skipped_summary(self, **kwargs):
        self.summaries.append((kwargs["reason"], kwargs["skipped_count"]))


async def test_hooks_fire_per_skip_in_order_after_the_rows_are_written():
    observer = _SkipObserver()
    register_engine_hooks(observer)
    saga, steps = await _saga(5, when={1: "false", 2: "false", 3: "false"})

    await process_saga_event(_complete_first(saga, steps))

    assert observer.skipped == [(steps[i].span_id, "SKIPPED") for i in (1, 2, 3)]
    assert observer.summaries == [("when_false", 3)]


async def test_skipping_every_remaining_step_completes_the_saga():
    observer = _SkipObserver()
    register_engine_hooks(observer)
    saga, steps = await _saga(4, when={1: "false", 2: "false", 3: "false"})

    await process_saga_event(_complete_first(saga, steps))

    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPLETED
    assert await _statuses(steps) == [StepStatus.COMPLETED] + [StepStatus.SKIPPED] * 3
    # the skips were written before completion: nothing left PENDING for it to sweep up
    assert observer.summaries == [("when_false", 3)]


async def test_condition_error_after_skips_keeps_the_skips():
    saga, steps = await _saga(4, when={1: "false", 2: "steps.nope.output.x == 1"})

    await process_saga_event(_complete_first(saga, steps))

    statuses = await _statuses(steps)
    assert statuses[:3] == [StepStatus.COMPLETED, StepStatus.SKIPPED, StepStatus.FAILED]
    failed = await SagaStepInstance.get(span_id=steps[2].span_id)
    assert failed.error_details["code"] == "WHEN_EVALUATION_FAILED"
