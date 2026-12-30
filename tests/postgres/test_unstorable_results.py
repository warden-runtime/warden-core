"""Results Postgres cannot store still end the step, instead of leaving its saga waiting."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from common.agent_adapter import CompensationResult, ExecutionStepError, StepResult
from common.contracts import CommandType
from common.execution_timing import WorkerTimingAccumulator
from common.execution_usage import WorkerUsageAccumulator
from common.models import OutboxEvent, ProcessedCommand
from common.plugins.context import ExecutionScope
from common.schemas.worker import WorkerBlueprint
from workers import logic

pytestmark = pytest.mark.postgres

KEY, TRACE, SPAN = "unstorable", "a" * 32, "b" * 16
BAD = {"data": {"text": "nul \x00, half \ud83d", "number": float("nan")}}
CLEAN = {"data": {"text": "nul \ufffd, half \ufffd", "number": None}}


async def _run(outcome: Any, *, undo: bool = False) -> OutboxEvent:
    """Finish a claimed command with ``outcome`` and return the event the engine gets."""
    token = uuid.uuid4()
    await ProcessedCommand.create(idempotency_key=KEY, namespace="default", claim_token=token)

    async def run() -> Any:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    common: dict[str, Any] = {
        "run": run,
        "scope": ExecutionScope(
            namespace="default",
            trace_id=TRACE,
            step_span_id=SPAN,
            idempotency_key=KEY,
            command_type=CommandType.DO_COMMIT.value,
            worker_name="w",
        ),
        "worker_definition": WorkerBlueprint(
            kind="worker",
            name="w",
            version="1.0.0",
            provider="mock",
            model_name="m",
            system_prompt="x",
        ),
        "idempotency_key": KEY,
        "claim_token": token,
        "handler_started_at": datetime.now(UTC),
        "namespace": "default",
        "saga_trace_id": TRACE,
        "step_span_id": SPAN,
        "timing_acc": WorkerTimingAccumulator(),
        "usage_acc": WorkerUsageAccumulator(),
    }
    if undo:
        await logic._run_compensation_command(**common)
    else:
        await logic._run_forward_command(
            **common,
            failure_log_prefix="Step",
            generic_error_code="step_failed",
            success_log_message="Reported %s",
        )
    assert (await ProcessedCommand.get(idempotency_key=KEY)).result_emitted
    return await OutboxEvent.get()


@pytest.mark.parametrize("undo", [False, True])
async def test_unstorable_characters_are_replaced(undo: bool) -> None:
    result = CompensationResult(output=BAD) if undo else StepResult(output=BAD)
    event = await _run(result, undo=undo)
    assert event.event_type == ("STEP_COMPENSATED" if undo else "STEP_COMPLETED")
    # Absent and null are the same here: the event leaves out fields that are null.
    assert event.payload["output"]["data"]["text"] == CLEAN["data"]["text"]
    assert event.payload["output"]["data"].get("number") is None


async def test_unstorable_error_details_are_replaced() -> None:
    event = await _run(ExecutionStepError("x", error_details={"code": "C", "error": "a\x00b"}))
    assert event.event_type == "STEP_FAILED"
    assert event.payload["error_details"] == {"code": "C", "error": "a\ufffdb"}


@pytest.mark.parametrize("undo", [False, True])
async def test_result_that_cannot_be_saved_is_reported_as_a_failure(
    undo: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without the cleanup, Postgres itself rejects the result.
    monkeypatch.setattr(logic, "storable_json", lambda value: value)
    monkeypatch.setattr("common.outbox.storable_json", lambda value: value)
    result = CompensationResult(output=BAD) if undo else StepResult(output=BAD)
    event = await _run(result, undo=undo)
    assert event.event_type == ("COMPENSATION_FAILED" if undo else "STEP_FAILED")
    assert event.payload["error_details"]["code"] == "RESULT_NOT_SAVED"
