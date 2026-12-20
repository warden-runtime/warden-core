"""trigger_step(locked_step=...): reuse the caller's locked row, reject a mismatched one."""

from __future__ import annotations

import pytest
from common.models import SagaInstance, SagaStatus, SagaStepInstance, StepStatus
from engine.logic import trigger_step
from tests.factories import create_saga_with_steps
from tortoise.transactions import in_transaction


async def _locked(saga: SagaInstance, conn) -> SagaInstance:
    locked = (
        await SagaInstance.filter(trace_id=saga.trace_id).using_db(conn).select_for_update().first()
    )
    assert locked is not None
    return locked


@pytest.mark.asyncio
async def test_trigger_step_dispatches_the_supplied_locked_row():
    saga, steps = await create_saga_with_steps(step_count=2, status=SagaStatus.RUNNING)
    async with in_transaction() as conn:
        locked_saga = await _locked(saga, conn)
        row = (
            await SagaStepInstance.filter(span_id=steps[1].span_id)
            .using_db(conn)
            .select_for_update()
            .first()
        )
        await trigger_step(locked_saga, row.forward_seq, db_conn=conn, locked_step=row)

    assert (await SagaStepInstance.get(span_id=steps[1].span_id)).status == StepStatus.IN_PROGRESS


@pytest.mark.asyncio
async def test_trigger_step_rejects_locked_row_for_another_forward_seq():
    saga, steps = await create_saga_with_steps(step_count=2, status=SagaStatus.RUNNING)
    with pytest.raises(ValueError, match="is not forward_seq=0"):
        async with in_transaction() as conn:
            locked_saga = await _locked(saga, conn)
            wrong = await SagaStepInstance.filter(span_id=steps[1].span_id).using_db(conn).first()
            await trigger_step(locked_saga, steps[0].forward_seq, db_conn=conn, locked_step=wrong)

    assert (await SagaStepInstance.get(span_id=steps[0].span_id)).status == StepStatus.PENDING
    assert (await SagaStepInstance.get(span_id=steps[1].span_id)).status == StepStatus.PENDING
