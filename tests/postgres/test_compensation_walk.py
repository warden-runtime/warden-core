"""LIFO compensation walk on Postgres: SQL-side candidate selection, one locked row per hop."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import asyncpg
import pytest
from common.catalog_artifacts import intern_artifact
from common.messaging.postgres import _asyncpg_dsn
from common.models import (
    OutboxEvent,
    ProcessedCommand,
    ProcessedIngestEvent,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.plugins import register_engine_hooks
from common.plugins.noop import NoOpEngineLifecycleHooks
from common.processed_command_claim import record_call_sent
from common.topics import TOPIC_WORKER_COMMANDS
from engine.logic import process_saga_event
from engine.recovery import (
    _build_compensation_command_for_step,
    enqueue_compensation_retry,
    enqueue_retry_forward,
    enqueue_start_compensation,
)
from engine.recovery_errors import RecoveryConflictError
from tests.factories import TEST_COMPENSATION_DEF, create_saga_with_steps
from tests.unit.test_compensation_skip import (
    test_compensation_candidate_q_matches_python_predicates as _candidate_q_parity,
)
from tortoise import Tortoise

pytestmark = pytest.mark.postgres

STEP_TABLE = "saga_step_instances"


async def _saga(
    statuses: list[StepStatus], *, compensated: set[int], kinds=None, sent: set[int] | None = None
):
    """Saga whose step i has ``statuses[i]``; steps in ``compensated`` declare compensation.

    Steps in ``sent`` (default: the completed ones) have sent a tool call.
    """
    saga, steps = await create_saga_with_steps(step_count=len(statuses), status=SagaStatus.RUNNING)
    for i, step in enumerate(steps):
        step.status = statuses[i]
        step.compensation_definition = TEST_COMPENSATION_DEF if i in compensated else None
        step.step_kind = (kinds or {}).get(i, "reason")
        called = statuses[i] == StepStatus.COMPLETED if sent is None else i in sent
        step.call_sent_at = datetime.now(UTC) if called else None
        await step.save(
            update_fields=["status", "compensation_definition", "step_kind", "call_sent_at"]
        )
    return saga, steps


def _failed(saga, step, code: str = "TOOL_ERROR") -> dict:
    return {
        "event_type": "STEP_FAILED",
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        "step_span_id": step.span_id,
        "error_code": code,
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
        StepStatus.IN_PROGRESS,  # 5 fails without having called anything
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


@pytest.mark.parametrize("code", ["TOOL_INVOKE_FAILED", "STEP_TIMEOUT", "no code we know"])
@pytest.mark.parametrize("called", [True, False])
async def test_failed_step_is_undone_if_it_sent_a_call(code: str, called: bool):
    """Only the recorded call decides. What the failure is called changes nothing."""
    saga, steps = await _saga(
        _done(3), compensated={0, 3}, sent={0, 1, 2, 3} if called else {0, 1, 2}
    )
    await process_saga_event(_failed(saga, steps[3], code=code))
    [undo] = await _undo_rows(saga)
    assert undo.compensates_span_id == steps[3 if called else 0].span_id
    await steps[3].refresh_from_db()
    assert (steps[3].status, steps[3].error_code) == (StepStatus.FAILED, code)


@pytest.mark.parametrize("called", [True, False])
async def test_first_step_failure_undoes_itself_or_ends_the_saga(called: bool):
    saga, steps = await _saga(_done(0), compensated={0}, sent={0} if called else set())
    await process_saga_event(_failed(saga, steps[0]))
    await saga.refresh_from_db()
    assert saga.status == (SagaStatus.COMPENSATING if called else SagaStatus.FAILED)
    assert len(await _undo_rows(saga)) == int(called)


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


# --- only records decide --------------------------------------------------------------------


async def _roll_back(failure: dict) -> tuple:
    """Fail the last of four steps with ``failure``; return everything Warden decided."""
    saga, steps = await _saga(_done(3), compensated={0, 1, 3}, sent={0, 2, 3})
    await process_saga_event({**_failed(saga, steps[3]), **failure})
    seqs = {step.span_id: step.forward_seq for step in steps}
    undone = []
    while undo := await SagaStepInstance.get_or_none(
        saga_trace_id=saga.trace_id,
        compensates_span_id__isnull=False,
        status=StepStatus.COMPENSATING,
    ):
        undone.append(seqs[undo.compensates_span_id])
        await process_saga_event(_compensated(saga, undo))
    await saga.refresh_from_db()
    await steps[3].refresh_from_db()
    return saga.status, steps[3].status, undone


@pytest.mark.parametrize(
    "failure",
    [
        {"error_code": code, "error_details": details, "output": details}
        for code in ("STEP_FAILED", "STEP_TIMEOUT", "HUMAN_REJECTED", "timeout", "?")
        for details in (
            None,
            {},
            {"message": "TIMEOUT: deadline exceeded", "code": "TIMEOUT", "error": "timed out"},
        )
    ],
)
async def test_codes_and_messages_never_change_the_outcome(failure: dict):
    assert await _roll_back(failure) == (SagaStatus.COMPENSATED, StepStatus.FAILED, [3, 0])


# --- an undo that lacks a value -------------------------------------------------------------


async def _held_for_a_missing_value():
    saga, steps = await _saga(_done(2), compensated={0, 1, 2}, sent={0, 1, 2})
    steps[2].compensation_definition = {
        **TEST_COMPENSATION_DEF,
        "with": {"payment_id": {"from": "$.steps.step_2.output.data.id"}},
    }
    steps[2].output_payload = None
    await steps[2].save(update_fields=["compensation_definition", "output_payload"])
    await process_saga_event(_failed(saga, steps[2]))
    await saga.refresh_from_db()
    return saga, steps


async def test_undo_without_its_values_waits_for_an_operator():
    saga, steps = await _held_for_a_missing_value()
    assert saga.status == SagaStatus.AWAITING_RECOVERY
    assert await _undo_rows(saga) == []
    await steps[2].refresh_from_db()
    assert steps[2].error_code == "TOOL_ERROR"
    assert list(steps[2].error_details["undo_values_missing"]) == ["payment_id"]
    assert not await OutboxEvent.filter(
        saga_trace_id=saga.trace_id, destination_topic=TOPIC_WORKER_COMMANDS
    ).exists()


async def test_operator_skips_one_undo_and_the_walk_goes_on():
    saga, steps = await _held_for_a_missing_value()
    ids = {"namespace": saga.namespace, "trace_id": saga.trace_id}

    with pytest.raises(RecoveryConflictError, match="allow_destructive"):
        await enqueue_retry_forward(**ids, step_span_id=steps[2].span_id)
    await enqueue_start_compensation(**ids, step_span_id=steps[2].span_id, skip_undo=True)

    await saga.refresh_from_db()
    assert saga.status == SagaStatus.COMPENSATING
    skipped, undo1 = await _undo_rows(saga)
    assert (skipped.compensates_span_id, skipped.status) == (steps[2].span_id, StepStatus.SKIPPED)
    assert (undo1.compensates_span_id, undo1.status) == (
        steps[1].span_id,
        StepStatus.COMPENSATING,
    )
    await process_saga_event(_compensated(saga, undo1))
    await process_saga_event(_compensated(saga, (await _undo_rows(saga))[-1]))
    await saga.refresh_from_db()
    assert saga.status == SagaStatus.COMPENSATED


async def test_an_optional_undo_value_is_left_out_also_on_retry():
    saga, steps = await _saga(_done(1), compensated={0}, sent={0})
    steps[0].compensation_definition = {
        **TEST_COMPENSATION_DEF,
        "with": {"note": {"from": "$.input.note"}},
        "inputs": {"note": {"required": False}},
    }
    await steps[0].save(update_fields=["compensation_definition"])
    await process_saga_event(_failed(saga, steps[1]))

    await saga.refresh_from_db()
    assert saga.status == SagaStatus.COMPENSATING
    [undo] = await _undo_rows(saga)
    assert undo.resolved_arguments == {}
    assert (await _undo_command(saga, undo))["original_input"] == {}

    await steps[0].refresh_from_db()
    retried = await _build_compensation_command_for_step(
        saga=saga, comp_step=undo, forward=steps[0]
    )
    assert retried.original_input == {}


async def _held_at_a_completed_step():
    saga, steps = await _saga(_done(2), compensated={0, 1}, sent={0, 1})
    steps[1].compensation_definition = {
        **TEST_COMPENSATION_DEF,
        "with": {"payment_id": {"from": "$.steps.step_1.output.data.id"}},
    }
    await steps[1].save(update_fields=["compensation_definition"])
    await process_saga_event(_failed(saga, steps[2]))
    await saga.refresh_from_db()
    assert saga.status == SagaStatus.AWAITING_RECOVERY
    return saga, steps


async def test_going_forward_again_clears_the_held_undo():
    saga, steps = await _held_at_a_completed_step()
    await steps[1].refresh_from_db()
    assert "undo_values_missing" in steps[1].error_details

    await enqueue_retry_forward(
        namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=steps[2].span_id
    )
    await steps[1].refresh_from_db()
    assert steps[1].error_details is None
    assert steps[1].status == StepStatus.COMPLETED


async def test_a_completed_step_further_back_can_be_skipped_too():
    """The walk can stop at any step, not only at the one that failed."""
    saga, steps = await _held_at_a_completed_step()
    ids = {"namespace": saga.namespace, "trace_id": saga.trace_id}

    for wrong in (steps[1], steps[2]):  # would only stop at the same step again
        with pytest.raises(RecoveryConflictError, match=f"'{steps[1].step_id}'.*skip_undo"):
            await enqueue_start_compensation(**ids, step_span_id=wrong.span_id)
    await saga.refresh_from_db()
    assert saga.status == SagaStatus.AWAITING_RECOVERY
    with pytest.raises(RecoveryConflictError, match="no undo left"):  # it never sent a call
        await enqueue_start_compensation(**ids, step_span_id=steps[2].span_id, skip_undo=True)
    await enqueue_start_compensation(**ids, step_span_id=steps[1].span_id, skip_undo=True)
    assert [row.compensates_span_id for row in await _undo_rows(saga)] == [
        steps[1].span_id,
        steps[0].span_id,
    ]


async def test_no_way_forward_once_something_was_undone():
    saga, steps = await _saga(_done(1), compensated={0}, sent={0})
    await process_saga_event(_failed(saga, steps[1]))
    await SagaInstance.filter(trace_id=saga.trace_id).update(status=SagaStatus.AWAITING_RECOVERY)
    with pytest.raises(RecoveryConflictError, match="have been undone"):
        await enqueue_retry_forward(
            namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=steps[1].span_id
        )


# --- an undo step with its own policy or review ---------------------------------------------


async def _gated_undo(cel: str | None = None, **gates):
    """Three steps; the last fails, and the undo of step 1 declares ``gates``."""
    saga, steps = await _saga(_done(2), compensated={0, 1}, sent={0, 1})
    if cel is not None:
        body = {"name": "limit", "version": "1", "cel": cel}
        pin = await intern_artifact(
            namespace=saga.namespace, kind="policy", ref="limit.yaml", body=body
        )
        gates |= {"policy": "limit.yaml", "policy_artifact_id": str(pin)}
    steps[1].compensation_definition = {
        **TEST_COMPENSATION_DEF,
        "worker": "undo-worker",
        "with": {"amount": {"value": 500}},
        **gates,
    }
    await steps[1].save(update_fields=["compensation_definition"])
    await process_saga_event(_failed(saga, steps[2]))
    await saga.refresh_from_db()
    await steps[1].refresh_from_db()
    return saga, steps


# Everything a policy can look at, as it is for an undo.
_SEES_THE_UNDO = (
    "phase == 'before_commit' && arguments.amount == 500 && tool.name == 'void_payment' "
    "&& step.id == 'step_1' && step.kind == 'commit' && worker.name == 'undo-worker' "
    "&& saga.status == 'COMPENSATING'"
)


async def test_an_undo_that_passes_its_policy_is_sent():
    saga, steps = await _gated_undo(_SEES_THE_UNDO, hitl=False)
    assert saga.status == SagaStatus.COMPENSATING
    [undo] = await _undo_rows(saga)
    assert undo.compensates_span_id == steps[1].span_id
    assert steps[1].error_details is None


@pytest.mark.parametrize(
    ("cel", "gates", "reason"),
    [
        ("arguments.amount <= 100", {}, "policy_denied"),
        ("arguments.amount <= 100", {"hitl": True}, "policy_denied"),
        ("arguments.nope <= 100", {}, "policy_error"),
        ("true", {"hitl": True}, "review"),
        (None, {"hitl": True}, "review"),
        (None, {"policy": "never-interned.yaml"}, "policy_error"),
    ],
)
async def test_a_gated_undo_waits_for_approval_and_then_goes_on(cel, gates, reason):
    saga, steps = await _gated_undo(cel, **gates)
    ids = {"namespace": saga.namespace, "trace_id": saga.trace_id}
    assert saga.status == SagaStatus.AWAITING_RECOVERY
    assert await _undo_rows(saga) == []
    held = steps[1].error_details["undo_needs_approval"]
    assert (held["reason"], held["tool"]) == (reason, "void_payment")
    assert held["arguments"] == {"amount": 500}
    assert ("message" in held) is (reason == "policy_error")
    assert steps[1].status == StepStatus.COMPLETED

    with pytest.raises(RecoveryConflictError, match=f"'{steps[1].step_id}'.*approve_undo"):
        await enqueue_start_compensation(**ids, step_span_id=steps[2].span_id)
    with pytest.raises(RecoveryConflictError, match="no undo waiting for approval"):
        await enqueue_start_compensation(**ids, step_span_id=steps[0].span_id, approve_undo=True)
    assert await _undo_rows(saga) == []

    await enqueue_start_compensation(**ids, step_span_id=steps[1].span_id, approve_undo=True)
    [undo1] = await _undo_rows(saga)
    command = await _undo_command(saga, undo1)
    assert command["original_input"] == {"amount": 500}
    await steps[1].refresh_from_db()
    assert steps[1].error_details is None
    with pytest.raises(RecoveryConflictError, match="COMPENSATING"):  # approved once, sent once
        await enqueue_start_compensation(**ids, step_span_id=steps[1].span_id, approve_undo=True)

    await process_saga_event(_compensated(saga, undo1))
    await process_saga_event(_compensated(saga, (await _undo_rows(saga))[-1]))
    await saga.refresh_from_db()
    assert saga.status == SagaStatus.COMPENSATED


async def test_a_gated_undo_can_be_skipped():
    saga, steps = await _gated_undo(hitl=True)
    await enqueue_start_compensation(
        namespace=saga.namespace,
        trace_id=saga.trace_id,
        step_span_id=steps[1].span_id,
        skip_undo=True,
    )
    undo1, undo0 = await _undo_rows(saga)
    assert (undo1.status, undo0.status) == (StepStatus.SKIPPED, StepStatus.COMPENSATING)


async def test_going_forward_again_clears_an_undo_that_waits_for_approval():
    saga, steps = await _gated_undo(hitl=True)
    await enqueue_retry_forward(
        namespace=saga.namespace, trace_id=saga.trace_id, step_span_id=steps[2].span_id
    )
    await steps[1].refresh_from_db()
    assert steps[1].error_details is None


async def test_the_undo_of_the_failed_step_keeps_its_error_while_it_waits():
    saga, steps = await _saga(_done(1), compensated={1}, sent={1})
    steps[1].compensation_definition = {**TEST_COMPENSATION_DEF, "hitl": True}
    await steps[1].save(update_fields=["compensation_definition"])
    await process_saga_event({**_failed(saga, steps[1]), "error_details": {"message": "boom"}})
    await steps[1].refresh_from_db()
    assert steps[1].error_details["message"] == "boom"

    await enqueue_start_compensation(
        namespace=saga.namespace,
        trace_id=saga.trace_id,
        step_span_id=steps[1].span_id,
        approve_undo=True,
    )
    [undo] = await _undo_rows(saga)
    failure = (await _undo_command(saga, undo))["failure_reason"]
    assert (failure["code"], failure["message"]) == ("TOOL_ERROR", "boom")
    assert "undo_needs_approval" not in failure


async def test_an_approval_held_for_a_missing_value_is_refused():
    saga, steps = await _held_for_a_missing_value()
    with pytest.raises(RecoveryConflictError, match="no undo waiting for approval"):
        await enqueue_start_compensation(
            namespace=saga.namespace,
            trace_id=saga.trace_id,
            step_span_id=steps[2].span_id,
            approve_undo=True,
        )


async def test_closing_a_step_and_permitting_a_call_exclude_each_other():
    """Whoever gets the row first wins: never a call for a step whose undo was decided without it."""
    saga, steps = await _saga(_done(1), compensated={1}, sent=set())
    key = steps[1].idempotency_key
    claim = await ProcessedCommand.create(idempotency_key=key, namespace=saga.namespace)
    sent, _ = await asyncio.gather(
        record_call_sent(
            step_span_id=steps[1].span_id,
            idempotency_key=key,
            claim_token=claim.claim_token,
            may_repeat=False,
        ),
        process_saga_event(_failed(saga, steps[1])),
    )
    assert bool(await _undo_rows(saga)) is sent


async def test_operator_settles_a_failed_undo_and_the_walk_goes_on():
    saga, steps = await _saga(_done(2), compensated={0, 1}, sent={0, 1})
    ids = {"namespace": saga.namespace, "trace_id": saga.trace_id}
    skip = {**ids, "step_span_id": steps[1].span_id, "skip_undo": True}
    await process_saga_event(_failed(saga, steps[2]))
    [undo1] = await _undo_rows(saga)
    with pytest.raises(RecoveryConflictError, match="COMPENSATING"):  # it may still succeed
        await enqueue_start_compensation(**skip)

    failure = {**_failed(saga, undo1), "event_type": "COMPENSATION_FAILED"}
    await process_saga_event(failure)
    await saga.refresh_from_db()
    assert saga.status == SagaStatus.FAILED
    claim = await ProcessedCommand.create(
        idempotency_key=undo1.idempotency_key, namespace=saga.namespace
    )
    with pytest.raises(RecoveryConflictError, match="still running"):
        await enqueue_start_compensation(**skip)
    await ProcessedCommand.filter(claim_token=claim.claim_token).update(result_emitted=True)
    with pytest.raises(RecoveryConflictError, match="failed undo of this step"):
        await enqueue_start_compensation(**{**skip, "step_span_id": steps[0].span_id})
    await enqueue_start_compensation(**skip)

    undo1, undo0 = await _undo_rows(saga)
    assert (undo1.status, undo1.error_code) == (StepStatus.SKIPPED, "TOOL_ERROR")
    assert (undo0.compensates_span_id, undo0.status) == (steps[0].span_id, StepStatus.COMPENSATING)
    assert not await OutboxEvent.filter(  # the old undo command can never be delivered again
        destination_topic=TOPIC_WORKER_COMMANDS, idempotency_key=undo1.idempotency_key
    ).exists()
    with pytest.raises(RecoveryConflictError, match="SKIPPED"):
        await enqueue_compensation_retry(**ids, step_span_id=undo1.span_id)

    await _fail_again(saga, undo1)
    await process_saga_event(_compensated(saga, undo0))
    await saga.refresh_from_db()
    assert saga.status == SagaStatus.COMPENSATED


async def _fail_again(saga, undo) -> None:
    """A second failure report for an undo the operator has settled changes nothing."""
    await ProcessedIngestEvent.all().delete()
    await process_saga_event({**_failed(saga, undo), "event_type": "COMPENSATION_FAILED"})
    await undo.refresh_from_db()
    assert undo.status == StepStatus.SKIPPED
    await saga.refresh_from_db()
    assert saga.status == SagaStatus.COMPENSATING


async def test_an_old_and_a_new_worker_never_both_send_the_call():
    """The claim changes hands while both workers ask to send: exactly one of them may."""
    for _ in range(20):
        saga, steps = await _saga(_done(1), compensated=set(), sent=set())
        key = steps[1].idempotency_key
        ask = {"step_span_id": steps[1].span_id, "idempotency_key": key, "may_repeat": False}
        old = await ProcessedCommand.create(idempotency_key=key, namespace=saga.namespace)

        async def take_over(ask=ask, key=key, saga=saga) -> bool:
            await ProcessedCommand.filter(idempotency_key=key).delete()
            new = await ProcessedCommand.create(idempotency_key=key, namespace=saga.namespace)
            return await record_call_sent(**ask, claim_token=new.claim_token)

        sent = await asyncio.gather(
            record_call_sent(**ask, claim_token=old.claim_token), take_over()
        )
        assert sum(sent) == 1
