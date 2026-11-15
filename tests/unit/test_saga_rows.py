"""``engine.saga_rows``: the saga lock omits the blueprint; code that needs it loads it."""

from __future__ import annotations

import pytest
from common.models import SagaInstance, SagaStatus
from engine.saga_rows import (
    SAGA_BLUEPRINT_FIELDS,
    SAGA_STATE_FIELDS,
    load_loop_definition,
    load_saga_fields,
    lock_saga,
)
from tests.factories import create_saga_with_steps
from tortoise.exceptions import IncompleteInstanceError
from tortoise.transactions import in_transaction

BLUEPRINT = [{"id": "a", "kind": "reason", "prompt_definition": "p"}]
LOOPS = {
    "l": {"id": "l", "body": []},
    'o\'dd "loop" $.x': {"id": "odd", "max_iterations": 2},
}


async def _saga() -> SagaInstance:
    saga, _ = await create_saga_with_steps(step_count=1, status=SagaStatus.RUNNING)
    saga.frozen_steps = BLUEPRINT
    saga.loop_definitions = LOOPS
    await saga.save(update_fields=["frozen_steps", "loop_definitions"])
    return saga


def test_state_fields_are_every_column_but_the_blueprint():
    columns = set(SagaInstance._meta.fields_db_projection)
    assert set(SAGA_STATE_FIELDS) == columns - set(SAGA_BLUEPRINT_FIELDS)
    assert {"status", "context", "loop_state", "parent_trace_id"} <= set(SAGA_STATE_FIELDS)


async def test_locked_saga_carries_state_but_not_the_blueprint():
    saga = await _saga()
    async with in_transaction() as conn:
        locked = await lock_saga(saga.trace_id, namespace=saga.namespace, conn=conn)
        assert locked is not None
        assert locked.status == SagaStatus.RUNNING
        assert locked.context == saga.context
        for name in SAGA_BLUEPRINT_FIELDS:
            with pytest.raises(AttributeError):  # loud, never a silent None
                getattr(locked, name)


async def test_lock_saga_matches_namespace():
    saga = await _saga()
    async with in_transaction() as conn:
        assert await lock_saga(saga.trace_id, namespace="other", conn=conn) is None
        assert await lock_saga("missing", conn=conn) is None
        assert await lock_saga(saga.trace_id, conn=conn) is not None


async def test_load_saga_fields_loads_only_what_is_missing(mocker):
    saga = await _saga()
    async with in_transaction() as conn:
        locked = await lock_saga(saga.trace_id, conn=conn)
        locked.status = SagaStatus.COMPLETED  # unsaved change must survive the load
        refresh = mocker.spy(SagaInstance, "refresh_from_db")

        await load_saga_fields(locked, "frozen_steps", conn=conn)
        assert locked.frozen_steps == BLUEPRINT
        assert not hasattr(locked, "loop_definitions")
        await load_saga_fields(locked, "frozen_steps", "loop_definitions", conn=conn)
        assert locked.loop_definitions == LOOPS
        await load_saga_fields(locked, *SAGA_BLUEPRINT_FIELDS, conn=conn)  # all loaded: no read

        assert [c.kwargs["fields"] for c in refresh.call_args_list] == [
            ["frozen_steps"],
            ["loop_definitions"],
        ]
        assert locked.status == SagaStatus.COMPLETED
        await locked.save(using_db=conn, update_fields=["status"])  # the test's own change


async def test_load_saga_fields_is_a_no_op_on_a_fully_loaded_saga(mocker):
    saga = await _saga()
    full = await SagaInstance.get(trace_id=saga.trace_id)
    refresh = mocker.spy(SagaInstance, "refresh_from_db")
    async with in_transaction() as conn:
        await load_saga_fields(full, *SAGA_BLUEPRINT_FIELDS, conn=conn)
    refresh.assert_not_called()


async def test_locked_saga_cannot_be_saved_whole():
    """A full-row save would have to write columns it never read: refused, not guessed."""
    saga = await _saga()
    async with in_transaction() as conn:
        locked = await lock_saga(saga.trace_id, conn=conn)
        with pytest.raises(IncompleteInstanceError):
            await locked.save(using_db=conn)


async def test_load_loop_definition_reads_one_key(mocker):
    saga = await _saga()
    async with in_transaction() as conn:
        locked = await lock_saga(saga.trace_id, conn=conn)
        query = mocker.spy(conn, "execute_query_dict")

        assert await load_loop_definition(locked, "l", conn=conn) == LOOPS["l"]
        odd = 'o\'dd "loop" $.x'  # bound as a parameter, never spliced into SQL or a path
        assert await load_loop_definition(locked, odd, conn=conn) == LOOPS[odd]
        assert await load_loop_definition(locked, "missing", conn=conn) is None
        assert await load_loop_definition(locked, "l", conn=conn) == LOOPS["l"]  # cached

        assert query.call_count == 3
        assert not hasattr(locked, "loop_definitions")  # the column itself is never loaded


async def test_load_loop_definition_without_loops_is_none():
    saga, _ = await create_saga_with_steps(step_count=1, status=SagaStatus.RUNNING)
    async with in_transaction() as conn:
        locked = await lock_saga(saga.trace_id, conn=conn)
        assert await load_loop_definition(locked, "l", conn=conn) is None


async def test_load_loop_definition_uses_a_loaded_column(mocker):
    saga = await _saga()
    full = await SagaInstance.get(trace_id=saga.trace_id)
    async with in_transaction() as conn:
        query = mocker.spy(conn, "execute_query_dict")
        assert await load_loop_definition(full, "l", conn=conn) == LOOPS["l"]
        assert await load_loop_definition(full, "missing", conn=conn) is None
        query.assert_not_called()
