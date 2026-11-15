"""Postgres outbox producer: one conflict-tolerant INSERT per publish (no savepoints).

A duplicate keyed write is absorbed by ``ON CONFLICT … DO NOTHING`` without aborting the
caller's transaction. Inserted rows match the ``OutboxEvent`` field encoding used by create.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from common.messaging.notify import topic_to_notify_channel
from common.messaging.postgres import PostgresQueueProducer, _asyncpg_dsn
from common.models import OutboxEvent, OutboxStatus, SagaStatus, StepStatus
from engine.logic import process_saga_event
from tests.factories import create_saga_with_steps
from tortoise import Tortoise
from tortoise.transactions import in_transaction

pytestmark = pytest.mark.postgres

TOPIC = "test-outbox-publish"
SAVEPOINT_KINDS = {"SAVEPOINT", "RELEASE", "ROLLBACK"}


def _headers(idempotency_key: str | None = "k-1", **overrides) -> dict:
    headers = {
        "namespace": "default",
        "saga_trace_id": "a" * 32,
        "step_span_id": "b" * 16,
        "event_type": "DO_STEP",
        "idempotency_key": idempotency_key,
        "trace_context": {"traceparent": "00-abc-def-01"},
    }
    headers.update(overrides)
    return headers


async def test_published_row_matches_orm_defaults():
    before = datetime.now(UTC) - timedelta(seconds=1)
    await PostgresQueueProducer().publish(TOPIC, {"x": [1, {"y": None}]}, headers=_headers())

    row = await OutboxEvent.get(destination_topic=TOPIC)
    assert isinstance(row.id, uuid.UUID)
    assert row.namespace == "default"
    assert row.saga_trace_id == "a" * 32
    assert row.step_span_id == "b" * 16
    assert row.event_type == "DO_STEP"
    assert row.idempotency_key == "k-1"
    assert row.payload == {"x": [1, {"y": None}]}
    assert row.trace_context == {"traceparent": "00-abc-def-01"}
    assert row.status == OutboxStatus.PENDING
    assert row.created_at >= before and row.updated_at >= before


async def test_duplicate_in_transaction_keeps_it_usable_without_savepoints(sql_recorder):
    producer = PostgresQueueProducer()
    async with sql_recorder.recording():
        async with in_transaction() as conn:
            await producer.publish(TOPIC, {"n": 1}, headers=_headers(), conn=conn)
            await producer.publish(TOPIC, {"n": 2}, headers=_headers(), conn=conn)  # duplicate
            # Later work in the same transaction must still succeed and commit.
            await producer.publish(TOPIC, {"n": 3}, headers=_headers("k-2"), conn=conn)

    rows = await OutboxEvent.filter(destination_topic=TOPIC).order_by("idempotency_key")
    assert [(r.idempotency_key, r.payload) for r in rows] == [("k-1", {"n": 1}), ("k-2", {"n": 3})]
    kinds = {s.kind for s in sql_recorder.statements}
    assert not kinds & SAVEPOINT_KINDS, sql_recorder.describe()
    assert sql_recorder.count("INSERT", "outbox_events") == 3, sql_recorder.describe()


async def test_unkeyed_events_are_never_deduplicated():
    producer = PostgresQueueProducer()
    await producer.publish(TOPIC, {"n": 1}, headers=_headers(None))
    await producer.publish(TOPIC, {"n": 2}, headers=_headers(None))
    assert await OutboxEvent.filter(destination_topic=TOPIC).count() == 2


async def test_same_key_in_other_namespace_or_topic_is_not_a_duplicate():
    producer = PostgresQueueProducer()
    await producer.publish(TOPIC, {}, headers=_headers())
    await producer.publish(TOPIC, {}, headers=_headers(namespace="tenant-b"))
    await producer.publish(f"{TOPIC}-other", {}, headers=_headers())
    assert await OutboxEvent.filter(idempotency_key="k-1").count() == 3


async def test_publish_without_conn_autocommits():
    await PostgresQueueProducer().publish(TOPIC, {"n": 1}, headers=_headers())
    # Visible from a different pooled connection → committed, not left in an open txn.
    async with in_transaction() as other:
        assert await OutboxEvent.filter(destination_topic=TOPIC).using_db(other).count() == 1


async def test_engine_dispatch_issues_no_savepoints(sql_recorder):
    saga, steps = await create_saga_with_steps(step_count=3, status=SagaStatus.RUNNING)
    steps[0].status = StepStatus.IN_PROGRESS
    await steps[0].save(update_fields=["status"])

    async with sql_recorder.recording():
        await process_saga_event(
            {
                "event_type": "STEP_COMPLETED",
                "saga_trace_id": saga.trace_id,
                "namespace": saga.namespace,
                "step_span_id": steps[0].span_id,
                "output": {"data": {}},
            }
        )

    assert sql_recorder.count("INSERT", "outbox_events") == 1, sql_recorder.describe()
    assert not {s.kind for s in sql_recorder.statements} & SAVEPOINT_KINDS, sql_recorder.describe()


async def test_notify_wake_fires_for_insert_but_not_for_duplicate(postgres_url, migrations_dir):
    """The AFTER INSERT wake trigger must not fire for a skipped (conflicting) row."""
    sql = await asyncio.to_thread(
        (migrations_dir / "005_outbox_notify_trigger.sql").read_text, encoding="utf-8"
    )
    await Tortoise.get_connection("default").execute_script(sql)

    notifications: list[str] = []
    listener = await asyncpg.connect(_asyncpg_dsn(postgres_url))
    try:
        await listener.add_listener(
            topic_to_notify_channel(TOPIC), lambda *_args: notifications.append("wake")
        )
        producer = PostgresQueueProducer()
        await producer.publish(TOPIC, {}, headers=_headers())
        await producer.publish(TOPIC, {}, headers=_headers())  # duplicate: no row, no wake
        await asyncio.sleep(0.2)
    finally:
        await listener.close()
        await Tortoise.get_connection("default").execute_script(
            "DROP TRIGGER IF EXISTS outbox_events_notify_pending ON outbox_events;"
        )

    assert notifications == ["wake"]


@pytest.mark.schema_migration
async def test_publish_against_migrated_schema(postgres_url, migrations_dir):
    """Conflict target must resolve against the migration-defined unique constraint."""
    conn = Tortoise.get_connection("default")
    await conn.execute_script("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;")
    try:
        for path in sorted(migrations_dir.glob("*.sql")):
            sql = await asyncio.to_thread(path.read_text, encoding="utf-8")
            await conn.execute_script(sql)

        producer = PostgresQueueProducer()
        async with in_transaction() as txn:
            await producer.publish(TOPIC, {"n": 1}, headers=_headers(), conn=txn)
            await producer.publish(TOPIC, {"n": 2}, headers=_headers(), conn=txn)
        rows = await OutboxEvent.filter(destination_topic=TOPIC)
        assert [r.payload for r in rows] == [{"n": 1}]
    finally:
        await conn.execute_script("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;")
        await Tortoise.generate_schemas()
