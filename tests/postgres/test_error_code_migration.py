"""Migration 023 splits error codes from details and records which steps may have acted."""

from __future__ import annotations

import asyncio

import pytest
from common.models import SagaStepInstance
from tests.factories import create_saga_with_steps
from tortoise import Tortoise

pytestmark = pytest.mark.postgres

# (kind, old status, old details) -> (status, error_code, details, may have sent a call)
CASES = [
    (
        ("reason", "TIMED_OUT", {"code": "TIMEOUT", "error": "slow"}),
        ("FAILED", "STEP_TIMEOUT", {"error": "slow"}, True),
    ),
    (
        ("commit", "FAILED", {"code": "no_submit_call", "message": "m"}),
        ("FAILED", "NO_SUBMIT_CALL", {"message": "m"}, True),
    ),
    (("commit", "FAILED", {"error": "x"}), ("FAILED", "STEP_FAILED", {"error": "x"}, True)),
    (("commit", "FAILED", None), ("FAILED", "STEP_FAILED", None, True)),
    (("commit", "COMPLETED", None), ("COMPLETED", None, None, True)),
    (("commit", "AWAITING_HUMAN", None), ("AWAITING_HUMAN", None, None, False)),
    (("reason", "AWAITING_HUMAN", None), ("AWAITING_HUMAN", None, None, True)),
    (("reason", "PENDING", None), ("PENDING", None, None, False)),
    (("reason", "SKIPPED", None), ("SKIPPED", None, None, False)),
    (("spawn_sagas", "COMPLETED", None), ("COMPLETED", None, None, False)),
]


async def test_stored_steps_are_split(migrations_dir) -> None:
    _, steps = await create_saga_with_steps(step_count=len(CASES))
    db = Tortoise.get_connection("default")
    for step, ((kind, status, details), _) in zip(steps, CASES, strict=True):
        await SagaStepInstance.filter(span_id=step.span_id).update(
            step_kind=kind, error_details=details
        )
        await db.execute_query(
            "UPDATE saga_step_instances SET status = $1 WHERE span_id = $2", [status, step.span_id]
        )

    path = migrations_dir / "023_step_error_code_and_call_sent.sql"
    await db.execute_script(await asyncio.to_thread(path.read_text))

    for step, (old, expected) in zip(steps, CASES, strict=True):
        await step.refresh_from_db()
        actual = (
            step.status,
            step.error_code,
            step.error_details,
            step.call_sent_at is not None,
        )
        assert actual == expected, old
