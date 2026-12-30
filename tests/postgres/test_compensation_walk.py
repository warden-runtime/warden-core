"""LIFO compensation walk on Postgres: SQL-side candidate selection, one locked row per hop."""

from __future__ import annotations

import asyncpg
import pytest
from common.messaging.postgres import _asyncpg_dsn
from common.models import OutboxEvent, SagaInstance, SagaStatus, SagaStepInstance, StepStatus
from common.plugins import register_engine_hooks
from common.plugins.noop import NoOpEngineLifecycleHooks
from common.topics import TOPIC_WORKER_COMMANDS
from engine.logic import process_saga_event
from tests.factories import TEST_COMPENSATION_DEF, create_saga_with_steps
from tests.unit.test_compensation_skip import (
    test_compensation_candidate_q_matches_python_predicates as _candidate_q_parity,
)
from tortoise import Tortoise

pytestmark = pytest.mark.postgres

STEP_TABLE = "saga_step_instances"


async def _saga(statuses: list[StepStatus], *, compensated: set[int], kinds=None):
    """Saga whose step i has ``statuses[i]``; steps in ``compensated`` declare compensation."""
    saga, steps = await create_saga_with_steps(step_count=len(statuses), status=SagaStatus.RUNNING)
    for i, step in enumerate(steps):
        step.status = statuses[i]
        step.compensation_definition = TEST_COMPENSATION_DEF if i in compensated else None
        step.step_kind = (kinds or {}).get(i, "reason")
        await step.save(update_fields=["status", "compensation_definition", "step_kind"])
    return saga, steps


def _failed(saga, step, code: str = "TOOL_ERROR") -> dict:
    return {
        "event_type": "STEP_FAILED",
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        "step_span_id": step.span_id,
        "error_details": {"code": code},
    }


def _compensated(saga, undo) -> dict:
    return {
        "event_type": "STEP_COMPENSATED",
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        "step_span_id": undo.span_id,
        "output": {"data": {}},
    }


async def _undo_rows(saga) -> list[SagaStepInstance]:
    return await SagaStepInstance.filter(
        saga_trace_id=saga.trace_id, compensates_span_id__isnull=False
    ).order_by("-forward_seq")


def _done(n_before_failure: int) -> list[StepStatus]:
    return [StepStatus.COMPLETED] * n_before_failure + [StepStatus.IN_PROGRESS]


@pytest.mark.parametrize("n_steps", [3, 30])
async def test_walk_cost_is_independent_of_saga_size(sql_recorder, n_steps):
    """Failure at the last step with only step 0 compensatable: the walk locks the failed step
    and step 0 — never the (n-2) rows in between — in a saga-size-independent statement count."""
    saga, steps = await _saga(_done(n_steps - 1), compensated={0})

    async with sql_recorder.recording():
        await process_saga_event(_failed(saga, steps[-1]))

    locked = [s for s in sql_recorder.statements if s.table == STEP_TABLE and s.locked]
    assert [sid for s in locked for sid in s.span_ids] == [steps[-1].span_id, steps[0].span_id], (
        sql_recorder.describe()
    )
    assert sql_recorder.rows_read(STEP_TABLE) == 2, sql_recorder.describe()
    # failed step + one candidate query (its undo probes run inside it, not as extra queries)
    assert sql_recorder.count("SELECT", STEP_TABLE) == 2, sql_recorder.describe()
    [undo] = await _undo_rows(saga)
    assert undo.compensates_span_id == steps[0].span_id


async def test_walk_with_nothing_to_undo_is_one_query(sql_recorder):
    saga, steps = await _saga(_done(20), compensated=set())

    async with sql_recorder.recording():
        await process_saga_event(_failed(saga, steps[-1]))

    assert sql_recorder.rows_read(STEP_TABLE, locked=True) == 1, sql_recorder.describe()  # failed
    assert sql_recorder.count("SELECT", STEP_TABLE) == 2, sql_recorder.describe()
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPENSATED


class _LockProbe(NoOpEngineLifecycleHooks):
    """While the engine transaction is open, try to lock each step row from another session."""

    def __init__(self, dsn: str, span_ids: list[str]) -> None:
        self.dsn, self.span_ids = dsn, span_ids
        self.locked_by_engine: set[str] = set()

    async def on_compensation_scheduled(self, **kwargs):
        other = await asyncpg.connect(self.dsn)
        try:
            for span_id in self.span_ids:
                try:
                    async with other.transaction():
                        await other.execute(
                            f"SELECT 1 FROM {STEP_TABLE} WHERE span_id = $1 FOR UPDATE NOWAIT",
                            span_id,
                        )
                except asyncpg.LockNotAvailableError:
                    self.locked_by_engine.add(span_id)
        finally:
            await other.close()


async def test_only_the_failed_step_and_the_undo_target_are_row_locked(postgres_url):
    saga, steps = await _saga(_done(6), compensated={1})
    probe = _LockProbe(_asyncpg_dsn(postgres_url), [s.span_id for s in steps])
    register_engine_hooks(probe)

    await process_saga_event(_failed(saga, steps[-1]))

    assert probe.locked_by_engine == {steps[-1].span_id, steps[1].span_id}


async def test_lifo_order_over_mixed_rows():
    """Undo order skips: no compensation (1), not eligible (2: SKIPPED), join_sagas (3)."""
    statuses = [
        StepStatus.COMPLETED,  # 0 compensatable
        StepStatus.COMPLETED,  # 1 no compensation declared
        StepStatus.SKIPPED,  # 2 declared, but never ran
        StepStatus.COMPLETED,  # 3 join_sagas: never compensated
        StepStatus.COMPLETED,  # 4 compensatable
        StepStatus.IN_PROGRESS,  # 5 fails (clean → undo starts at 4)
    ]
    saga, steps = await _saga(statuses, compensated={0, 2, 3, 4}, kinds={3: "join_sagas"})

    await process_saga_event(_failed(saga, steps[5]))
    [undo4] = await _undo_rows(saga)
    assert undo4.compensates_span_id == steps[4].span_id

    await process_saga_event(_compensated(saga, undo4))
    rows = await _undo_rows(saga)
    assert [r.compensates_span_id for r in rows] == [steps[4].span_id, steps[0].span_id]
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPENSATING

    await process_saga_event(_compensated(saga, rows[1]))
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == SagaStatus.COMPENSATED
    commands = await OutboxEvent.filter(
        saga_trace_id=saga.trace_id, destination_topic=TOPIC_WORKER_COMMANDS
    ).count()
    assert commands == 2


@pytest.mark.parametrize("code", ["SYSTEM_CRASH", "RESULT_NOT_SAVED"])
async def test_dirty_failure_includes_failing_step(code: str):
    saga, steps = await _saga(_done(3), compensated={3})
    await process_saga_event(_failed(saga, steps[3], code=code))
    [undo] = await _undo_rows(saga)
    assert undo.compensates_span_id == steps[3].span_id


async def test_already_compensated_candidate_is_passed_over():
    """Re-walk (e.g. operator start-compensation) skips forwards whose undo already succeeded."""
    saga, steps = await _saga(_done(3), compensated={0, 2})
    await process_saga_event(_failed(saga, steps[3]))
    [undo2] = await _undo_rows(saga)
    undo2.status = StepStatus.COMPENSATED
    await undo2.save(update_fields=["status"])

    from engine.logic import trigger_compensation
    from tortoise.transactions import in_transaction

    async with in_transaction() as conn:
        fresh = await SagaInstance.get(trace_id=saga.trace_id).using_db(conn)
        await trigger_compensation(fresh, forward_seq=2, db_conn=conn)

    rows = await _undo_rows(saga)
    assert [r.compensates_span_id for r in rows] == [steps[2].span_id, steps[0].span_id]


async def test_in_flight_undo_stops_the_walk():
    saga, steps = await _saga(_done(3), compensated={0, 2})
    await process_saga_event(_failed(saga, steps[3]))  # undo for step 2 now COMPENSATING

    from engine.logic import trigger_compensation
    from tortoise.transactions import in_transaction

    async with in_transaction() as conn:
        fresh = await SagaInstance.get(trace_id=saga.trace_id).using_db(conn)
        await trigger_compensation(fresh, forward_seq=2, db_conn=conn)

    assert len(await _undo_rows(saga)) == 1  # no duplicate undo, step 0 not scheduled yet


async def test_json_null_compensation_block_is_not_compensated():
    """A JSONB ``null`` literal is NOT NULL in SQL but ``None`` in Python: must be skipped."""
    saga, steps = await _saga(_done(2), compensated={0, 1})
    await Tortoise.get_connection("default").execute_query(
        f"UPDATE {STEP_TABLE} SET compensation_definition = 'null'::jsonb WHERE span_id = $1",
        [steps[1].span_id],
    )

    await process_saga_event(_failed(saga, steps[2]))

    [undo] = await _undo_rows(saga)
    assert undo.compensates_span_id == steps[0].span_id


async def test_candidate_q_parity_on_postgres():
    """Same SQL-vs-Python parity matrix as the SQLite unit test, on the production dialect."""
    await _candidate_q_parity()


# --- undo dispatch budget -------------------------------------------------------------------
# Scheduling one undo is: one candidate query (undo probes inside it), one INSERT of the undo
# row (dispatch timing already set), one outbox INSERT. No worker-definition read, no UPDATE of
# the row just inserted.


def _assert_one_undo_dispatch(rec, undo: SagaStepInstance) -> None:
    assert rec.count("SELECT", "worker_definitions") == 0, rec.describe()
    assert rec.count("INSERT", STEP_TABLE) == 1, rec.describe()
    assert rec.count("INSERT", "outbox_events") == 1, rec.describe()
    assert undo.span_id not in rec.updates_per_row(STEP_TABLE, "span_id"), rec.describe()
    # the event's own step row + one candidate query
    assert rec.count("SELECT", STEP_TABLE) == 2, rec.describe()


async def _undo_command(saga, undo) -> dict:
    row = await OutboxEvent.get(
        saga_trace_id=saga.trace_id,
        destination_topic=TOPIC_WORKER_COMMANDS,
        step_span_id=undo.span_id,
    )
    return row.payload


async def test_first_undo_dispatch_budget(sql_recorder):
    from common.execution_timing import DISPATCH_PERF_ANCHOR_KEY

    saga, steps = await _saga(_done(3), compensated={0, 2})

    async with sql_recorder.recording():
        await process_saga_event(_failed(saga, steps[3]))

    [undo] = await _undo_rows(saga)
    assert undo.compensates_span_id == steps[2].span_id
    _assert_one_undo_dispatch(sql_recorder, undo)
    # dispatch timing was written by the INSERT (schedule buckets are omitted when 0 ms)
    assert DISPATCH_PERF_ANCHOR_KEY in undo.pending_engine_timing
    assert "engine" in undo.pending_engine_timing


async def test_next_undo_dispatch_budget(sql_recorder):
    saga, steps = await _saga(_done(3), compensated={0, 2})
    await process_saga_event(_failed(saga, steps[3]))
    [undo2] = await _undo_rows(saga)

    async with sql_recorder.recording():
        await process_saga_event(_compensated(saga, undo2))

    undo2_done, undo0 = await _undo_rows(saga)
    assert undo2_done.status == StepStatus.COMPENSATED
    assert undo0.compensates_span_id == steps[0].span_id
    _assert_one_undo_dispatch(sql_recorder, undo0)


async def test_rewalk_past_compensated_rows_is_one_query(sql_recorder):
    """Forwards whose undo already succeeded are filtered in SQL, not visited one by one."""
    saga, steps = await _saga(_done(4), compensated={0, 1, 2, 3})
    await process_saga_event(_failed(saga, steps[4]))
    for _ in range(3):  # undo 3, 2, 1 succeed; undo 0 dispatched
        in_flight = [r for r in await _undo_rows(saga) if r.status == StepStatus.COMPENSATING]
        await process_saga_event(_compensated(saga, in_flight[0]))
    undo0 = [r for r in await _undo_rows(saga) if r.compensates_span_id == steps[0].span_id][0]
    await OutboxEvent.filter(step_span_id=undo0.span_id).delete()
    await undo0.delete()  # as if undo 0 had never been scheduled

    from engine.logic import trigger_compensation
    from engine.saga_rows import lock_saga
    from tortoise.transactions import in_transaction

    async with sql_recorder.recording():
        async with in_transaction() as conn:
            fresh = await lock_saga(saga.trace_id, conn=conn)
            await trigger_compensation(fresh, forward_seq=3, db_conn=conn)

    assert sql_recorder.count("SELECT", STEP_TABLE) == 1, sql_recorder.describe()
    [redone] = [r for r in await _undo_rows(saga) if r.status == StepStatus.COMPENSATING]
    assert redone.compensates_span_id == steps[0].span_id


async def test_undo_command_snapshot_needs_no_worker_definition_row():
    """The snapshot is the resolved worker version; whether a catalog row exists is the
    worker's concern when it executes the command (it loads the definition itself)."""
    from common.models import WorkerDefinition

    saga, steps = await _saga(_done(1), compensated={0})
    assert not await WorkerDefinition.exists()

    await process_saga_event(_failed(saga, steps[1]))

    [undo] = await _undo_rows(saga)
    payload = await _undo_command(saga, undo)
    assert payload["worker_snapshot"] == {"version": undo.worker_version}
    assert payload["worker_version"] == undo.worker_version
