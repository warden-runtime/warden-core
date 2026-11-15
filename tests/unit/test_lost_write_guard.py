"""Self-tests for the test-only lost-write guard (tests/lost_write_guard.py)."""

from __future__ import annotations

import engine.logic
import pytest
from common.models import SagaInstance, SagaStatus, SagaStepInstance
from tests.factories import create_saga_with_steps
from tests.lost_write_guard import install

# The autouse guard is disabled here so each test can install its own and inspect violations.
pytestmark = pytest.mark.allow_unsaved_mutations


@pytest.fixture
def violations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    found: list[str] = []
    install(monkeypatch, found)
    return found


async def test_saved_mutation_is_not_a_violation(violations):
    saga, _ = await create_saga_with_steps(step_count=1, status=SagaStatus.RUNNING)
    async with engine.logic.in_transaction() as conn:
        row = await SagaInstance.filter(trace_id=saga.trace_id).using_db(conn).first()
        row.status = SagaStatus.COMPLETED
        await row.save(using_db=conn, update_fields=["status"])
    assert violations == []


async def test_unsaved_mutation_is_reported(violations):
    saga, _ = await create_saga_with_steps(step_count=1, status=SagaStatus.RUNNING)
    async with engine.logic.in_transaction() as conn:
        row = await SagaInstance.filter(trace_id=saga.trace_id).using_db(conn).first()
        row.status = SagaStatus.COMPLETED  # never saved
    assert len(violations) == 1
    assert "SagaInstance" in violations[0] and ".status changed in memory" in violations[0]


async def test_partial_save_missing_a_changed_field_is_reported(violations):
    _, steps = await create_saga_with_steps(step_count=1, status=SagaStatus.RUNNING)
    async with engine.logic.in_transaction() as conn:
        row = await SagaStepInstance.filter(span_id=steps[0].span_id).using_db(conn).first()
        row.error_details = {"code": "X"}
        row.output_payload = {"data": {"in_place": True}}
        await row.save(using_db=conn, update_fields=["error_details"])  # output_payload forgotten
    assert violations == [
        f"SagaStepInstance(pk={steps[0].span_id!r}).output_payload changed in memory but never "
        "saved in the engine transaction"
    ]


async def test_in_place_json_mutation_is_detected(violations):
    saga, _ = await create_saga_with_steps(step_count=1, status=SagaStatus.RUNNING)
    async with engine.logic.in_transaction() as conn:
        row = await SagaInstance.filter(trace_id=saga.trace_id).using_db(conn).first()
        row.context["steps"]["x"] = {"output": {}}  # nested in-place mutation, no reassignment
    assert any(".context changed in memory" in v for v in violations)


async def test_partial_model_without_changes_is_not_a_violation(violations):
    """Unloaded fields of a partial (``.only()``) row are not "changed" (sentinel identity)."""
    saga, _ = await create_saga_with_steps(step_count=1, status=SagaStatus.RUNNING)
    async with engine.logic.in_transaction() as conn:
        row = (
            await SagaInstance.filter(trace_id=saga.trace_id)
            .using_db(conn)
            .only("trace_id", "status")
            .first()
        )
        assert not hasattr(row, "frozen_steps")
    assert violations == []


async def test_field_refresh_does_not_hide_other_unsaved_changes(violations):
    """``refresh_from_db(fields=[...])`` re-snapshots only those fields."""
    saga, _ = await create_saga_with_steps(step_count=1, status=SagaStatus.RUNNING)
    async with engine.logic.in_transaction() as conn:
        row = (
            await SagaInstance.filter(trace_id=saga.trace_id)
            .using_db(conn)
            .only("trace_id", "status")
            .first()
        )
        row.status = SagaStatus.COMPLETED  # never saved
        await row.refresh_from_db(fields=["frozen_steps"], using_db=conn)
    assert len(violations) == 1 and ".status changed in memory" in violations[0]
