"""Engine ingest of its own terminal notifications — fast SQLite coverage.

Postgres lock / statement-level guarantees live in ``tests/postgres/test_terminal_notifications.py``.
"""

from __future__ import annotations

import pytest
from common.exceptions import UnrecoverableError
from common.models import ProcessedIngestEvent, SagaInstance, SagaStatus
from engine.logic import SagaCompletedRejectedError, process_saga_event
from tests.factories import SagaDataFactory, create_saga_with_steps

CASES = [
    ("SAGA_COMPLETED", SagaStatus.COMPLETED),
    ("SAGA_FAILED", SagaStatus.FAILED),
    ("SAGA_COMPENSATED", SagaStatus.COMPENSATED),
]


def _event(saga, event_type: str) -> dict:
    return {"event_type": event_type, "saga_trace_id": saga.trace_id, "namespace": saga.namespace}


@pytest.mark.asyncio
@pytest.mark.parametrize(("event_type", "status"), CASES)
async def test_terminal_notification_is_skipped_and_tagged_on_the_span(
    memory_span_exporter, event_type, status
):
    saga, _ = await create_saga_with_steps(step_count=2, status=status)

    await process_saga_event(_event(saga, event_type))
    await process_saga_event(_event(saga, event_type))

    assert await ProcessedIngestEvent.all().count() == 0  # no dedup rows, ever
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == status
    spans = [s for s in memory_span_exporter.get_finished_spans() if s.name == event_type]
    assert len(spans) == 2
    for span in spans:
        assert span.attributes["ingest.skipped"] is True
        assert span.attributes["ingest.skip_reason"] == "terminal_notification"
        assert span.attributes["saga.id"] == saga.trace_id


@pytest.mark.asyncio
async def test_saga_completed_for_unknown_saga_still_raises():
    """An unknown saga still raises ``UnrecoverableError``; only COMPLETED short-circuits."""
    ghost = SagaDataFactory.stub()
    with pytest.raises(UnrecoverableError):
        await process_saga_event(_event(ghost, "SAGA_COMPLETED"))
    assert await ProcessedIngestEvent.all().count() == 0  # claim rolled back with the error


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [SagaStatus.RUNNING, SagaStatus.FAILED, SagaStatus.PENDING])
async def test_saga_completed_never_completes_a_saga(memory_span_exporter, status):
    saga, _ = await create_saga_with_steps(step_count=1, status=status)
    with pytest.raises(SagaCompletedRejectedError):
        await process_saga_event(_event(saga, "SAGA_COMPLETED"))
    assert (await SagaInstance.get(trace_id=saga.trace_id)).status == status
    assert await ProcessedIngestEvent.all().count() == 0
    (span,) = [s for s in memory_span_exporter.get_finished_spans() if s.name == "SAGA_COMPLETED"]
    assert not span.status.is_ok  # rejection is recorded on the ingest span


def test_rejection_is_an_unrecoverable_error():
    """Consumers treat it like any unprocessable event: the outbox row is marked FAILED."""
    assert issubclass(SagaCompletedRejectedError, UnrecoverableError)
