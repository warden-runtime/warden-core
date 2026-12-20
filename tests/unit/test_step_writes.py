"""engine.step_writes: staged fields are written by the next save, once; empty writes are no-ops."""

from __future__ import annotations

from unittest.mock import AsyncMock

from common.models import SagaStatus, SagaStepInstance, StepStatus
from engine.step_writes import flush_staged, save_fields, stage_fields, staged_fields
from tests.factories import create_saga_with_steps
from tortoise import Tortoise


async def _step() -> SagaStepInstance:
    _, steps = await create_saga_with_steps(step_count=1, status=SagaStatus.RUNNING)
    return await SagaStepInstance.get(span_id=steps[0].span_id)


async def test_staged_fields_ride_along_with_next_save_then_clear():
    step = await _step()
    conn = Tortoise.get_connection("default")
    step.status = StepStatus.IN_PROGRESS
    step.resolved_arguments = {"a": 1}
    stage_fields(step, "status", "resolved_arguments")
    stage_fields(step, "status")  # staging twice is idempotent
    assert staged_fields(step) == ("status", "resolved_arguments")

    step.error_details = {"code": "X"}
    await save_fields(step, conn=conn, fields=["error_details"])

    assert staged_fields(step) == ()
    fresh = await SagaStepInstance.get(span_id=step.span_id)
    assert fresh.status == StepStatus.IN_PROGRESS
    assert fresh.resolved_arguments == {"a": 1}
    assert fresh.error_details == {"code": "X"}


async def test_empty_write_never_issues_a_full_row_save():
    """Tortoise treats update_fields=[] as 'save every column' — must never reach save()."""
    step = await _step()
    step.save = AsyncMock()  # type: ignore[method-assign]
    conn = Tortoise.get_connection("default")

    await save_fields(step, conn=conn)
    await flush_staged(step, conn=conn)

    step.save.assert_not_awaited()


async def test_save_passes_exact_field_union():
    step = await _step()
    step.save = AsyncMock()  # type: ignore[method-assign]
    conn = Tortoise.get_connection("default")
    stage_fields(step, "status", "started_at")

    await save_fields(step, conn=conn, fields=["pending_engine_timing", "status"])

    step.save.assert_awaited_once_with(
        using_db=conn, update_fields=["status", "started_at", "pending_engine_timing"]
    )
