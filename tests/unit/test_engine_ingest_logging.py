"""Engine ingest logging: one structured INFO line per event, payloads only at DEBUG.

Event payloads (step output, tool arguments) are logged at DEBUG only and are not
serialized when DEBUG is off.
"""

from __future__ import annotations

import logging

import pytest
from common.contracts import StepCompletedIngestEvent
from common.models import SagaStatus, StepStatus
from engine.logic import process_saga_event
from pydantic import ValidationError
from tests.factories import create_saga_with_steps

MARKER = "PAYLOAD-MARKER-7f3a"


async def _completed_event() -> dict:
    saga, steps = await create_saga_with_steps(step_count=2, status=SagaStatus.RUNNING)
    steps[0].status = StepStatus.IN_PROGRESS
    await steps[0].save(update_fields=["status"])
    return {
        "event_type": "STEP_COMPLETED",
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        "step_span_id": steps[0].span_id,
        "output": {"data": {"secret": MARKER}},
    }


async def test_info_logs_one_structured_line_and_no_payload(caplog, mocker):
    event = await _completed_event()
    dump = mocker.spy(StepCompletedIngestEvent, "model_dump_json")

    with caplog.at_level(logging.INFO, logger="engine.logic"):
        await process_saga_event(event)

    records = [r for r in caplog.records if r.name == "engine.logic"]
    [ingest] = [r for r in records if r.getMessage() == "Ingesting STEP_COMPLETED"]
    assert ingest.levelno == logging.INFO
    assert ingest.event_type == "STEP_COMPLETED"
    assert ingest.step_span_id == event["step_span_id"]
    assert all(MARKER not in r.getMessage() for r in caplog.records)
    assert not any("-----" in r.getMessage() for r in records)  # banner gone
    dump.assert_not_called()  # payload not serialized for logging when DEBUG is off


async def test_debug_logs_the_payload(caplog):
    event = await _completed_event()

    with caplog.at_level(logging.DEBUG, logger="engine.logic"):
        await process_saga_event(event)

    [payload] = [r for r in caplog.records if MARKER in r.getMessage()]
    assert payload.levelno == logging.DEBUG


async def test_lifecycle_lines_carry_structured_fields(caplog):
    event = await _completed_event()

    with caplog.at_level(logging.INFO, logger="engine.logic"):
        await process_saga_event(event)

    [queued] = [r for r in caplog.records if r.getMessage().startswith("Queued DO_STEP")]
    assert queued.command == "DO_STEP"
    assert queued.forward_seq == 1


async def test_invalid_event_is_raised_not_logged_twice(caplog):
    with caplog.at_level(logging.DEBUG, logger="engine.logic"), pytest.raises(ValidationError):
        await process_saga_event({"event_type": "STEP_COMPLETED", "saga_trace_id": "x"})

    # The consumer logs the handler failure (with traceback); the engine does not.
    assert [r for r in caplog.records if r.name == "engine.logic"] == []


def test_leftover_pretty_json_setting_is_ignored(monkeypatch):
    from common.config import Settings

    monkeypatch.setenv("WARDEN_LOG_PRETTY_JSON", "true")
    assert not hasattr(Settings(), "log_pretty_json")
