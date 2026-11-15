"""Step completion writes only its ``context.steps`` entry, not the whole saga context.

``saga.context`` accumulates every step's output; rewriting it whole on each completion sent
(and re-parsed) O(saga outputs so far) per step — quadratic over a saga's life. The entry is now
written key-level (``jsonb_set(context, '{steps}', context->'steps' || $entry)``) in the same
saga UPDATE as the status change, with an identical resulting document.
"""

from __future__ import annotations

import pytest
from common.models import SagaInstance, SagaStatus, SagaStepInstance, StepStatus
from common.step_output import step_context_entry_for_saga
from engine.logic import process_saga_event
from tests.factories import create_saga_with_steps

pytestmark = pytest.mark.postgres

SAGA_TABLE = "saga_instances"
MARKER = "EARLIER-STEP-OUTPUT-"


def _completed(saga, step, data: dict) -> dict:
    return {
        "event_type": "STEP_COMPLETED",
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        "step_span_id": step.span_id,
        "output": {"data": data},
    }


async def _running_saga(n: int, *, context: dict, step_ids: list[str] | None = None):
    saga, steps = await create_saga_with_steps(step_count=n, status=SagaStatus.RUNNING)
    saga.context = context  # set directly: the factory replaces a falsy initial_context
    await saga.save(update_fields=["context"])
    for i, step in enumerate(steps):
        step.status = StepStatus.IN_PROGRESS if i == 0 else StepStatus.PENDING
        if step_ids:
            step.step_id = step_ids[i]
        await step.save(update_fields=["status", "step_id"])
    return saga, steps


def _saga_updates(rec) -> list:
    return [s for s in rec.statements if s.kind == "UPDATE" and s.table == SAGA_TABLE]


async def test_completion_sends_only_its_own_entry(sql_recorder):
    earlier = {
        f"done_{i}": step_context_entry_for_saga({"data": {"blob": MARKER + "x" * 4000}})
        for i in range(10)
    }
    context = {"input": {"q": 1}, "steps": earlier, "loops": {}}
    saga, steps = await _running_saga(3, context=context)

    async with sql_recorder.recording():
        await process_saga_event(_completed(saga, steps[0], {"answer": 42}))

    [update] = _saga_updates(sql_recorder)  # still one saga UPDATE (status + entry)
    assert "jsonb_set" in update.sql, update.sql
    assert {"status", "context"} <= set(update.set_columns)
    sent = "".join(str(a) for a in update.args)
    assert MARKER not in sent  # earlier outputs are not re-sent
    assert "42" in sent

    stored = (await SagaInstance.get(trace_id=saga.trace_id)).context
    expected_entry = step_context_entry_for_saga({"data": {"answer": 42}})
    assert stored == {**context, "steps": {**earlier, steps[0].step_id: expected_entry}}


async def test_a_whole_saga_run_yields_the_same_context_as_whole_writes():
    ids = ["plain", 'quo"te', "it's", "{br,ace}", "dollar$1", "a.b[0]"]
    saga, steps = await _running_saga(
        len(ids), context={"input": {}, "steps": {}, "loops": {}}, step_ids=ids
    )
    for i, step in enumerate(steps):
        await process_saga_event(_completed(saga, step, {"n": i, "id": ids[i]}))

    final = await SagaInstance.get(trace_id=saga.trace_id)
    assert final.status == SagaStatus.COMPLETED
    assert final.context == {
        "input": {},
        "loops": {},
        "steps": {
            step_id: step_context_entry_for_saga({"data": {"n": i, "id": step_id}})
            for i, step_id in enumerate(ids)
        },
    }


async def test_a_completion_replaces_an_earlier_entry_of_the_same_step():
    """Latest wins (loop iterations reuse step ids): the entry is replaced, not merged."""
    old = step_context_entry_for_saga({"data": {"stale": True, "kept": "no"}})
    saga, steps = await _running_saga(2, context={"input": {}, "steps": {"step_0": old}})

    await process_saga_event(_completed(saga, steps[0], {"fresh": True}))

    stored = (await SagaInstance.get(trace_id=saga.trace_id)).context["steps"]["step_0"]
    assert stored == step_context_entry_for_saga({"data": {"fresh": True}})


@pytest.mark.parametrize("context", [{}, {"input": {"q": 1}}])
async def test_context_without_a_steps_object_is_written_whole(sql_recorder, context):
    saga, steps = await _running_saga(2, context=context)

    async with sql_recorder.recording():
        await process_saga_event(_completed(saga, steps[0], {"ok": 1}))

    [update] = _saga_updates(sql_recorder)
    assert "jsonb_set" not in update.sql
    stored = (await SagaInstance.get(trace_id=saga.trace_id)).context
    entry = step_context_entry_for_saga({"data": {"ok": 1}})
    base = context or {"input": {}}
    assert stored == {**base, "steps": {"step_0": entry}}


async def test_held_step_completion_after_approval_writes_the_entry_key_level(sql_recorder):
    saga, steps = await _running_saga(
        2, context={"input": {}, "steps": {"old": step_context_entry_for_saga(None)}}
    )
    steps[0].hitl_required = True
    await steps[0].save(update_fields=["hitl_required"])
    await process_saga_event(_completed(saga, steps[0], {"draft": 1}))  # held

    async with sql_recorder.recording():
        await process_saga_event(
            {
                "event_type": "HUMAN_APPROVED",
                "saga_trace_id": saga.trace_id,
                "namespace": saga.namespace,
                "step_span_id": steps[0].span_id,
            }
        )

    [update] = _saga_updates(sql_recorder)
    assert "jsonb_set" in update.sql
    final = await SagaInstance.get(trace_id=saga.trace_id)
    assert final.status == SagaStatus.RUNNING
    assert final.context["steps"]["step_0"] == step_context_entry_for_saga({"data": {"draft": 1}})
    assert "old" in final.context["steps"]
    assert (await SagaStepInstance.get(span_id=steps[1].span_id)).status == StepStatus.IN_PROGRESS
