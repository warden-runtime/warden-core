"""The saga blueprint is read only where it is used; saga rows are read only as needed.

``saga_instances.frozen_steps`` holds the whole hydrated blueprint (every step's prompt
template, skills, policy and schemas) and ``loop_definitions`` every loop's body specs. They
never change after start, and only loop boundaries (``engine.loop_control``) and child-saga
spawn / join (``engine.child_sagas``) read them. The saga lock — per ingested event and per
operator recovery action — must therefore not load them (O(blueprint size) of transfer and
JSON decoding, under the lock); code that needs them loads just what it uses, for that saga:
``frozen_steps`` as one column, a loop's definition as one key of ``loop_definitions``.

Related: a join reads its children in a constant number of statements (no per-child reads),
and recovery writes only the columns it changes.
"""

from __future__ import annotations

import pytest
from common.models import (
    SagaDefinition,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from engine.api.saga_start import start_saga
from engine.logic import process_saga_event
from tests.factories import TEST_COMPENSATION_DEF, create_saga_with_steps
from tests.postgres.engine_harness import (
    FakeWorker,
    deploy_parent_child_definitions,
    ingest_pending_concurrently,
    parent_child_outputs,
)
from tests.postgres.test_saga_start_budget import _deploy

pytestmark = pytest.mark.postgres

SAGA_TABLE = "saga_instances"
BLUEPRINT_COLUMNS = ("frozen_steps", "loop_definitions")
FROZEN_SAGA_COLUMNS = {
    "frozen_steps", "loop_definitions", "definition_id", "definition_name", "definition_version",
}  # fmt: skip
# A realistic-looking blueprint, so a stray read would be visible in size, not just in SQL.
BLUEPRINT = [
    {"id": f"step_{i}", "kind": "reason", "prompt": "careful.j2", "prompt_artifact_id": "0" * 32}
    for i in range(4)
]


def _blueprint_reads(rec, column: str | None = None) -> list:
    columns = (column,) if column else BLUEPRINT_COLUMNS
    return [s for c in columns for s in rec.selects_column(SAGA_TABLE, c)]


def _assert_targeted(rec, trace_id: str) -> None:
    """Blueprint reads are lazy loads: no lock, one row, only blueprint columns, that saga.

    ``loop_definitions`` is never read whole: only one loop's key (``-> $n``).
    """
    for s in _blueprint_reads(rec):
        projection = s.sql.split(" FROM ", 1)[0]
        assert not s.locked, s.sql
        assert s.rows == 1, s.sql
        assert '"context"' not in projection and '"status"' not in projection, s.sql
        assert trace_id in s.args, (s.sql, s.args)
    for s in _blueprint_reads(rec, "loop_definitions"):
        assert '"loop_definitions" ->' in s.sql.split(" FROM ", 1)[0], s.sql


def _ev(saga, event_type: str, step=None, **extra) -> dict:
    ev = {"event_type": event_type, "saga_trace_id": saga.trace_id, "namespace": saga.namespace}
    if step is not None:
        ev["step_span_id"] = step.span_id
    return {**ev, **extra}


def _done(saga, step) -> dict:
    return _ev(saga, "STEP_COMPLETED", step, output={"data": {"ok": True}})


async def _linear_saga(n: int = 4, *, hitl_step: int | None = None):
    saga, steps = await create_saga_with_steps(step_count=n, status=SagaStatus.PENDING)
    saga.frozen_steps = BLUEPRINT
    await saga.save(update_fields=["frozen_steps"])
    steps[0].compensation_definition = TEST_COMPENSATION_DEF
    await steps[0].save(update_fields=["compensation_definition"])
    if hitl_step is not None:
        steps[hitl_step].hitl_required = True
        await steps[hitl_step].save(update_fields=["hitl_required"])
    return saga, steps


async def _undo_row(saga, forward) -> SagaStepInstance:
    return await SagaStepInstance.get(
        saga_trace_id=saga.trace_id, compensates_span_id=forward.span_id
    )


# --- linear sagas: no event reads the blueprint ---------------------------------------------


async def test_forward_hitl_and_compensation_events_never_read_the_blueprint(sql_recorder):
    """SAGA_STARTED, STEP_COMPLETED, HITL hold / HUMAN_RETRY / HUMAN_APPROVED, STEP_FAILED →
    undo dispatch, STEP_COMPENSATED → COMPENSATED, terminal re-ingest."""
    saga, steps = await _linear_saga(hitl_step=1)

    async with sql_recorder.recording():
        await process_saga_event(_ev(saga, "SAGA_STARTED"))
        await process_saga_event(_done(saga, steps[0]))
        await process_saga_event(_done(saga, steps[1]))  # held for review
        await process_saga_event(_ev(saga, "HUMAN_RETRY", steps[1]))
        await process_saga_event(_done(saga, steps[1]))  # held again
        await process_saga_event(_ev(saga, "HUMAN_APPROVED", steps[1]))
        await process_saga_event(
            _ev(saga, "STEP_FAILED", steps[2], error_details={"code": "TOOL_ERROR"})
        )
        undo = await _undo_row(saga, steps[0])
        await process_saga_event(_ev(saga, "STEP_COMPENSATED", undo, output={"data": {}}))
        await process_saga_event(_ev(saga, "SAGA_COMPENSATED"))

    assert _blueprint_reads(sql_recorder) == [], sql_recorder.describe()
    locks = [s for s in sql_recorder.statements if s.table == SAGA_TABLE and s.locked]
    assert len(locks) == 8  # the saga lock is still taken once per state-changing event
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPENSATED


async def test_rejection_completion_and_failed_compensation_never_read_the_blueprint(
    sql_recorder,
):
    rejected, r_steps = await _linear_saga(2, hitl_step=1)
    completed, c_steps = await _linear_saga(2)
    failed, f_steps = await _linear_saga(3)
    for saga, steps in ((rejected, r_steps), (completed, c_steps), (failed, f_steps)):
        await process_saga_event(_ev(saga, "SAGA_STARTED"))
        await process_saga_event(_done(saga, steps[0]))
    await process_saga_event(_done(rejected, r_steps[1]))  # held for review

    async with sql_recorder.recording():
        await process_saga_event(_ev(rejected, "HUMAN_REJECTED", r_steps[1]))
        await process_saga_event(_done(completed, c_steps[1]))  # last step → COMPLETED
        await process_saga_event(_ev(completed, "SAGA_COMPLETED"))
        await process_saga_event(
            _ev(failed, "STEP_FAILED", f_steps[1], error_details={"code": "TOOL_ERROR"})
        )
        undo = await _undo_row(failed, f_steps[0])
        await process_saga_event(
            _ev(failed, "COMPENSATION_FAILED", undo, error_details={"code": "UNDO_ERROR"})
        )

    assert _blueprint_reads(sql_recorder) == [], sql_recorder.describe()
    statuses = [
        (await SagaInstance.get(trace_id=s.trace_id)).status for s in (rejected, completed, failed)
    ]
    # rejection → step 0's undo dispatched (awaiting STEP_COMPENSATED)
    assert statuses == [SagaStatus.COMPENSATING, SagaStatus.COMPLETED, SagaStatus.FAILED]


# --- loops: each boundary loads only the column it needs -------------------------------------


async def _start_loop_saga(*, until_cel: str, max_iterations: int = 3) -> str:
    await _deploy(3)
    body = {
        "kind": "saga",
        "name": "lp",
        "namespace": "default",
        "version": "1.0.0",
        "steps": [
            {
                "id": "refine",
                "kind": "loop",
                "max_iterations": max_iterations,
                "until": {"cel": until_cel},
                "steps": [
                    {"id": "attempt", "use": "s0", "version": "1.0.0", "with": {}},
                    {"id": "check", "use": "s1", "version": "1.0.0", "with": {}},
                ],
            },
            {"id": "publish", "use": "s2", "version": "1.0.0", "with": {}},
        ],
    }
    await SagaDefinition.create(namespace="default", name="lp", version="1.0.0", body=body)
    trace_id = (
        await start_saga(namespace="default", name="lp", version="1.0.0", input={})
    ).trace_id
    await ingest_pending_concurrently()  # SAGA_STARTED → attempt (iteration 1) dispatched
    return trace_id


async def _complete(trace_id: str, step_id: str, iteration: int | None = None) -> None:
    filters = {"saga_trace_id": trace_id, "step_id": step_id}
    if iteration is not None:
        filters["iteration"] = iteration
    step = await SagaStepInstance.get(**filters)
    assert step.status == StepStatus.IN_PROGRESS, (step_id, iteration, step.status)
    await process_saga_event(
        {
            "event_type": "STEP_COMPLETED",
            "saga_trace_id": trace_id,
            "namespace": "default",
            "step_span_id": step.span_id,
            "output": {"data": {}},
        }
    )


async def test_loop_body_step_that_does_not_end_the_body_reads_no_blueprint(sql_recorder):
    trace_id = await _start_loop_saga(until_cel="loop.iteration >= 2")

    async with sql_recorder.recording():
        await _complete(trace_id, "attempt", 1)

    # the loop's definition tells whether the step ends its body; ``frozen_steps`` is not needed
    assert _blueprint_reads(sql_recorder, "frozen_steps") == [], sql_recorder.describe()
    (loop_read,) = _blueprint_reads(sql_recorder, "loop_definitions")
    assert "refine" in loop_read.args  # that loop's key only
    _assert_targeted(sql_recorder, trace_id)


async def test_loop_continue_reads_only_loop_definitions_once(sql_recorder):
    trace_id = await _start_loop_saga(until_cel="loop.iteration >= 2")
    await _complete(trace_id, "attempt", 1)

    async with sql_recorder.recording():
        await _complete(trace_id, "check", 1)  # until false → iteration 2 minted

    assert _blueprint_reads(sql_recorder, "frozen_steps") == [], sql_recorder.describe()
    assert len(_blueprint_reads(sql_recorder, "loop_definitions")) == 1, sql_recorder.describe()
    _assert_targeted(sql_recorder, trace_id)
    assert sql_recorder.columns_updated(SAGA_TABLE) & FROZEN_SAGA_COLUMNS == set()
    attempt_2 = await SagaStepInstance.get(saga_trace_id=trace_id, step_id="attempt", iteration=2)
    assert attempt_2.status == StepStatus.IN_PROGRESS


async def test_loop_exit_reads_each_blueprint_column_once_and_never_rewrites_them(sql_recorder):
    trace_id = await _start_loop_saga(until_cel="loop.iteration >= 2")
    await _complete(trace_id, "attempt", 1)
    await _complete(trace_id, "check", 1)
    await _complete(trace_id, "attempt", 2)

    async with sql_recorder.recording():
        await _complete(trace_id, "check", 2)  # until true → exit, mint ``publish``

    assert len(_blueprint_reads(sql_recorder, "frozen_steps")) == 1, sql_recorder.describe()
    assert len(_blueprint_reads(sql_recorder, "loop_definitions")) == 1, sql_recorder.describe()
    _assert_targeted(sql_recorder, trace_id)
    assert sql_recorder.columns_updated(SAGA_TABLE) & FROZEN_SAGA_COLUMNS == set()
    publish = await SagaStepInstance.get(saga_trace_id=trace_id, step_id="publish")
    assert publish.status == StepStatus.IN_PROGRESS

    async with sql_recorder.recording():
        await _complete(trace_id, "publish")
    assert _blueprint_reads(sql_recorder) == [], sql_recorder.describe()
    saga = await SagaInstance.get(trace_id=trace_id)
    assert saga.status == SagaStatus.COMPLETED
    assert saga.context["loops"]["refine"]["status"] == "exited"


async def test_exhausted_loop_fails_into_compensation_without_rewriting_the_blueprint(
    sql_recorder,
):
    trace_id = await _start_loop_saga(until_cel="false", max_iterations=1)
    await _complete(trace_id, "attempt", 1)

    async with sql_recorder.recording():
        await _complete(trace_id, "check", 1)  # until false at max_iterations → exhausted

    assert _blueprint_reads(sql_recorder, "frozen_steps") == [], sql_recorder.describe()
    _assert_targeted(sql_recorder, trace_id)
    assert sql_recorder.columns_updated(SAGA_TABLE) & FROZEN_SAGA_COLUMNS == set()
    saga = await SagaInstance.get(trace_id=trace_id)
    assert saga.context["loops"]["refine"]["status"] == "exhausted"
    assert saga.status in (SagaStatus.COMPENSATED, SagaStatus.FAILED, SagaStatus.COMPENSATING)


# --- child sagas: only the parent's blueprint, only where spawn / join need it ---------------


async def test_spawn_and_join_read_only_the_parents_blueprint(sql_recorder):
    children = 3
    await deploy_parent_child_definitions(children=children)
    parent_id = (
        await start_saga(namespace="default", name="conc-parent", version="1.0.0", input={})
    ).trace_id
    worker = FakeWorker(parent_child_outputs(children))

    async with sql_recorder.recording():
        for _ in range(50):
            ingested = await ingest_pending_concurrently()
            answered = await worker.answer_pending()
            if not ingested and not answered:
                break

    assert (await SagaInstance.get(trace_id=parent_id)).status == SagaStatus.COMPLETED
    assert _blueprint_reads(sql_recorder, "loop_definitions") == [], sql_recorder.describe()
    # spawn + one join check per child terminal (+ the join's own dispatch); never a child's
    # blueprint, never loaded together with the lock or with the children's rows
    _assert_targeted(sql_recorder, parent_id)
    assert 1 <= len(_blueprint_reads(sql_recorder, "frozen_steps")) <= children + 2


async def test_a_loop_step_reads_only_its_own_loops_definition(sql_recorder):
    """Two loops: a body step of the second loop reads that loop's key, once per event."""
    await _deploy(3)
    body = {
        "kind": "saga",
        "name": "two-loops",
        "namespace": "default",
        "version": "1.0.0",
        "steps": [
            {
                "id": "draft",
                "kind": "loop",
                "max_iterations": 2,
                "until": {"cel": "true"},
                "steps": [{"id": "d1", "use": "s0", "version": "1.0.0", "with": {}}],
            },
            {
                "id": "review",
                "kind": "loop",
                "max_iterations": 2,
                "until": {"cel": "loop.iteration >= 2"},
                "steps": [
                    {"id": "r1", "use": "s1", "version": "1.0.0", "with": {}},
                    {"id": "r2", "use": "s2", "version": "1.0.0", "with": {}},
                ],
            },
        ],
    }
    await SagaDefinition.create(namespace="default", name="two-loops", version="1.0.0", body=body)
    trace_id = (
        await start_saga(namespace="default", name="two-loops", version="1.0.0", input={})
    ).trace_id
    await ingest_pending_concurrently()
    await _complete(trace_id, "d1", 1)  # draft exits → review iteration 1 minted

    async with sql_recorder.recording():
        await _complete(trace_id, "r1", 1)

    (loop_read,) = _blueprint_reads(sql_recorder, "loop_definitions")
    assert "review" in loop_read.args and "draft" not in loop_read.args, loop_read.args
    assert _blueprint_reads(sql_recorder, "frozen_steps") == [], sql_recorder.describe()
    _assert_targeted(sql_recorder, trace_id)
    r2 = await SagaStepInstance.get(saga_trace_id=trace_id, step_id="r2", iteration=1)
    assert r2.status == StepStatus.IN_PROGRESS


# --- join: constant reads, whatever the child count ------------------------------------------


async def _park_parent_join(parent_id: str, children: int) -> list:
    """Run the parent to its parked join and start the children; their commands are pending."""
    from common.models import OutboxEvent, OutboxStatus
    from common.topics import TOPIC_WORKER_COMMANDS
    from tests.postgres.engine_harness import pending, row_payload

    worker = FakeWorker(parent_child_outputs(children))
    for _ in range(10):
        await ingest_pending_concurrently()
        rows = [r for r in await pending(TOPIC_WORKER_COMMANDS) if r.saga_trace_id == parent_id]
        if not rows:
            break
        await OutboxEvent.filter(id__in=[r.id for r in rows]).update(status=OutboxStatus.COMPLETED)
        for row in rows:
            await worker.handle(row_payload(row))
    await ingest_pending_concurrently()  # children's SAGA_STARTED → their step dispatched
    commands = await pending(TOPIC_WORKER_COMMANDS)
    assert len(commands) == children and all(c.saga_trace_id != parent_id for c in commands)
    return commands


def _child_result(command, *, fail: bool) -> dict:
    ev = {
        "saga_trace_id": command.saga_trace_id,
        "namespace": command.namespace,
        "step_span_id": command.step_span_id,
    }
    if fail:
        return {**ev, "event_type": "STEP_FAILED", "error_details": {"code": "TOOL_ERROR"}}
    return {**ev, "event_type": "STEP_COMPLETED", "output": {"data": {"ok": True, "n": 1}}}


async def _complete_join(rec, children: int) -> list[tuple[str, str]]:
    """Run a parent with ``children`` children (the first fails) to completion; return the
    statement shape of the child event that completes the join, after checking its output."""
    await deploy_parent_child_definitions(children=children)
    parent_id = (
        await start_saga(namespace="default", name="conc-parent", version="1.0.0", input={})
    ).trace_id
    commands = await _park_parent_join(parent_id, children)
    first, *middle, last = commands
    await process_saga_event(_child_result(first, fail=True))
    for command in middle:
        await process_saga_event(_child_result(command, fail=False))

    async with rec.recording():
        await process_saga_event(_child_result(last, fail=False))  # completes the join

    _assert_targeted(rec, parent_id)
    assert _blueprint_reads(rec, "loop_definitions") == []
    assert (await SagaInstance.get(trace_id=parent_id)).status == SagaStatus.COMPLETED
    join = await SagaStepInstance.get(saga_trace_id=parent_id, step_id="await_children")
    data = join.output_payload["data"]
    assert data["summary"] == {"total": children, "succeeded": children - 1, "failed": 1}
    by_child = {c["child_trace_id"]: c for c in data["children"]}
    failed = by_child[first.saga_trace_id]
    assert failed["status"] == "FAILED" and failed["output"] is None
    assert failed["error"]["code"] == "TOOL_ERROR"
    ok = by_child[last.saga_trace_id]
    assert ok["status"] == "COMPLETED" and ok["error"] is None
    assert ok["output"] == {"ok": True, "n": 1}
    assert [c["item_id"] for c in data["children"]] == [f"item-{i}" for i in range(children)]
    return [(s.kind, s.table) for s in rec.statements]


async def test_join_completion_cost_is_independent_of_child_count(sql_recorder):
    """Completing a parent join issues the same statement shape for 2 or 6 children; output unchanged."""
    from tests.postgres.conftest import _TRUNCATE_SQL
    from tortoise import Tortoise

    small = await _complete_join(sql_recorder, 2)
    small_log = sql_recorder.describe()
    await Tortoise.get_connection("default").execute_script(_TRUNCATE_SQL)
    large = await _complete_join(sql_recorder, 6)

    assert large == small, f"2 children:\n{small_log}\n6 children:\n{sql_recorder.describe()}"


# --- operator recovery: no blueprint reads, no whole-row writes ------------------------------

FROZEN_STEP_COLUMNS = {
    "prompt_artifact_id", "skills_artifact_ids", "policy_artifact_id", "input_ports", "tools_allow",
    "tools_bind", "resources_allow", "skills_allow", "parameters_spec", "output_schema_artifact_id",
    "output_schema_ref",
    "compensation_definition", "compensation_definition_name", "compensation_definition_version",
    "facts_extractors", "when_cel", "prompt_ref", "step_kind",
    "worker", "worker_version", "step_id", "step_name", "forward_seq", "order_index",
}  # fmt: skip


def _assert_recovery_reads_and_writes_only_what_it_needs(rec) -> None:
    assert _blueprint_reads(rec) == [], rec.describe()
    assert rec.columns_updated("saga_step_instances") & FROZEN_STEP_COLUMNS == set()
    assert rec.columns_updated(SAGA_TABLE) & FROZEN_SAGA_COLUMNS == set()


async def _held_saga():
    """Saga held at AWAITING_RECOVERY: step 0 (with undo) completed, step 1 failed."""
    saga, steps = await _linear_saga(3)
    await process_saga_event(_ev(saga, "SAGA_STARTED"))
    await process_saga_event(_done(saga, steps[0]))
    steps[1].on_failure_strategy = "await_operator"
    await steps[1].save(update_fields=["on_failure_strategy"])
    await process_saga_event(
        _ev(saga, "STEP_FAILED", steps[1], error_details={"code": "TOOL_ERROR"})
    )
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.AWAITING_RECOVERY
    return saga, steps


async def test_recovery_retry_forward(sql_recorder):
    from engine.recovery import enqueue_retry_forward

    saga, steps = await _held_saga()
    async with sql_recorder.recording():
        result = await enqueue_retry_forward(
            namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=steps[1].span_id
        )

    assert result["status"] == "scheduled"
    _assert_recovery_reads_and_writes_only_what_it_needs(sql_recorder)
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.RUNNING
    retried = await SagaStepInstance.get(span_id=steps[1].span_id)
    assert retried.status == StepStatus.IN_PROGRESS


async def test_recovery_start_compensation(sql_recorder):
    from engine.recovery import enqueue_start_compensation

    saga, steps = await _held_saga()
    async with sql_recorder.recording():
        result = await enqueue_start_compensation(
            namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=steps[1].span_id
        )

    assert result["status"] == "scheduled"
    _assert_recovery_reads_and_writes_only_what_it_needs(sql_recorder)
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPENSATING
    undo = await _undo_row(saga, steps[0])
    assert undo.status == StepStatus.COMPENSATING


@pytest.mark.parametrize("command", ["failed", "absent"])
async def test_recovery_retry_step(sql_recorder, command):
    """``failed``: the worker command is requeued (step reset in place); ``absent``: the step
    is re-dispatched under a new key."""
    from common.models import OutboxEvent, OutboxStatus
    from engine.recovery import enqueue_step_retry

    saga, steps = await _linear_saga(3)
    await process_saga_event(_ev(saga, "SAGA_STARTED"))
    step = await SagaStepInstance.get(span_id=steps[0].span_id)
    step.output_payload = {"data": {"partial": True}}
    await step.save(update_fields=["output_payload"])
    outbox = OutboxEvent.filter(idempotency_key=step.idempotency_key)
    if command == "failed":
        await outbox.update(status=OutboxStatus.FAILED)
    else:
        await outbox.delete()

    async with sql_recorder.recording():
        result = await enqueue_step_retry(
            namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=step.span_id
        )

    assert result["status"] == ("requeued" if command == "failed" else "scheduled")
    _assert_recovery_reads_and_writes_only_what_it_needs(sql_recorder)
    retried = await SagaStepInstance.get(span_id=step.span_id)
    assert retried.status == StepStatus.IN_PROGRESS and retried.output_payload is None


@pytest.mark.parametrize("command", ["pending", "absent"])
async def test_recovery_retry_compensation(sql_recorder, command):
    """``pending``: the undo command is still queued (requeue); ``absent``: it is rebuilt and
    emitted again — without reading the worker definition."""
    from common.models import OutboxEvent
    from engine.recovery import enqueue_compensation_retry

    saga, steps = await _linear_saga(3)
    await process_saga_event(_ev(saga, "SAGA_STARTED"))
    await process_saga_event(_done(saga, steps[0]))
    await process_saga_event(
        _ev(saga, "STEP_FAILED", steps[1], error_details={"code": "TOOL_ERROR"})
    )
    undo = await _undo_row(saga, steps[0])
    await process_saga_event(
        _ev(saga, "COMPENSATION_FAILED", undo, error_details={"code": "UNDO_ERROR"})
    )
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.FAILED
    if command == "absent":
        await OutboxEvent.filter(idempotency_key=undo.idempotency_key).delete()

    async with sql_recorder.recording():
        result = await enqueue_compensation_retry(
            namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=undo.span_id
        )

    assert result["status"] == ("requeued" if command == "pending" else "scheduled")
    _assert_recovery_reads_and_writes_only_what_it_needs(sql_recorder)
    assert sql_recorder.count("SELECT", "worker_definitions") == 0, sql_recorder.describe()
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPENSATING
    retried = await SagaStepInstance.get(span_id=undo.span_id)
    assert retried.status == StepStatus.COMPENSATING and retried.error_details is None
    resent = await OutboxEvent.get(idempotency_key=undo.idempotency_key)
    assert resent.payload["worker_snapshot"] == {"version": undo.worker_version}


async def test_loop_definition_read_binds_any_loop_id():
    """Postgres: the loop id is a bind parameter (``-> $2``), whatever characters it holds."""
    from engine.saga_rows import load_loop_definition, lock_saga
    from tortoise.transactions import in_transaction

    odd = 'o\'dd "loop" -> $1 {x}'
    loops = {"plain": {"id": "plain"}, odd: {"id": "odd", "body": [{"id": "b"}]}}
    saga, _ = await create_saga_with_steps(step_count=1, status=SagaStatus.RUNNING)
    saga.loop_definitions = loops
    await saga.save(update_fields=["loop_definitions"])

    async with in_transaction() as conn:
        locked = await lock_saga(saga.trace_id, conn=conn)
        assert await load_loop_definition(locked, odd, conn=conn) == loops[odd]
        assert await load_loop_definition(locked, "plain", conn=conn) == loops["plain"]
        assert await load_loop_definition(locked, "absent", conn=conn) is None
