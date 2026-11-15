"""Engine ingest dedup claim (SQLite path; Postgres behaviour in tests/postgres)."""

from __future__ import annotations

import pytest
from common.models import ProcessedIngestEvent, SagaStatus, StepStatus
from common.plugins import register_engine_hooks
from common.plugins.noop import NoOpEngineLifecycleHooks
from engine.logic import _claim_ingest_dedup_key, _ingest_dedup_claim_sql, process_saga_event
from tests.factories import create_saga_with_steps
from tortoise import Tortoise
from tortoise.transactions import in_transaction


class _RecordingHooks(NoOpEngineLifecycleHooks):
    def __init__(self) -> None:
        self.dedup: list[dict] = []

    async def on_ingest_deduplicated(self, **kwargs):
        self.dedup.append(kwargs)


async def test_claim_returns_true_once_then_false():
    async with in_transaction() as conn:
        assert await _claim_ingest_dedup_key("k1", conn=conn) is True
        assert await _claim_ingest_dedup_key("k1", conn=conn) is False
        assert await _claim_ingest_dedup_key("k2", conn=conn) is True
    assert await ProcessedIngestEvent.filter(event_dedup_key__in=["k1", "k2"]).count() == 2


async def test_duplicate_delivery_notifies_hook_with_dedup_key():
    hooks = _RecordingHooks()
    register_engine_hooks(hooks)
    saga, steps = await create_saga_with_steps(step_count=2, status=SagaStatus.RUNNING)
    steps[0].status = StepStatus.IN_PROGRESS
    await steps[0].save(update_fields=["status"])
    event = {
        "event_type": "STEP_COMPLETED",
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        "step_span_id": steps[0].span_id,
        "output": {"data": {}},
    }

    await process_saga_event(dict(event))
    assert hooks.dedup == []
    await process_saga_event(dict(event))

    assert len(hooks.dedup) == 1
    assert hooks.dedup[0]["dedup_reason"] == "processed_ingest_claim"
    assert hooks.dedup[0]["event_dedup_key"] == (
        f"{saga.trace_id}:STEP_COMPLETED:{steps[0].span_id}"
    )


def test_claim_sql_per_dialect():
    assert "$1, $2" in _ingest_dedup_claim_sql("postgres")
    assert "?, ?" in _ingest_dedup_claim_sql("sqlite")
    assert Tortoise.get_connection("default").capabilities.dialect == "sqlite"
    with pytest.raises(NotImplementedError):
        _ingest_dedup_claim_sql("mysql")
