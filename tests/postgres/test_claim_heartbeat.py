"""Claim renewal against real PostgreSQL: a running command is not redelivered."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from common.models import OutboxEvent, OutboxStatus, ProcessedCommand
from common.outbox_reap import run_outbox_maintenance_tick, stale_outbox_cutoff
from common.processed_command_claim import renew_claim
from common.topics import TOPIC_ORCHESTRATOR_EVENTS, TOPIC_WORKER_COMMANDS
from tortoise import Tortoise

pytestmark = pytest.mark.postgres

KEY = "heartbeat-key"


async def _running_command_from_long_ago() -> tuple[ProcessedCommand, OutboxEvent]:
    old = stale_outbox_cutoff() - timedelta(hours=1)
    claim = await ProcessedCommand.create(idempotency_key=KEY, namespace="default")
    await ProcessedCommand.filter(idempotency_key=KEY).update(created_at=old, heartbeat_at=old)
    row = await OutboxEvent.create(
        namespace="default",
        saga_trace_id="c" * 32,
        step_span_id="d" * 16,
        event_type="DO_STEP",
        destination_topic=TOPIC_WORKER_COMMANDS,
        idempotency_key=KEY,
        payload={},
        status=OutboxStatus.IN_PROGRESS,
    )
    await OutboxEvent.filter(id=row.id).update(updated_at=old)
    return claim, row


async def _reap() -> int:
    return await run_outbox_maintenance_tick(
        worker_commands_topic=TOPIC_WORKER_COMMANDS,
        engine_events_topic=TOPIC_ORCHESTRATOR_EVENTS,
    )


async def test_renewed_command_survives_the_reaper() -> None:
    claim, row = await _running_command_from_long_ago()
    assert await renew_claim(
        idempotency_key=KEY, claim_token=claim.claim_token, namespace="default"
    )
    assert await _reap() == 0
    await row.refresh_from_db()
    assert row.status == OutboxStatus.IN_PROGRESS
    assert await ProcessedCommand.filter(idempotency_key=KEY).exists()


async def test_command_without_renewals_is_redelivered_and_its_worker_loses_the_claim() -> None:
    claim, row = await _running_command_from_long_ago()
    assert await _reap() == 1
    await row.refresh_from_db()
    assert row.status == OutboxStatus.PENDING
    assert not await renew_claim(
        idempotency_key=KEY, claim_token=claim.claim_token, namespace="default"
    )


async def test_renewing_and_reaping_together_never_deadlock() -> None:
    for _ in range(20):
        claim, row = await _running_command_from_long_ago()
        await asyncio.gather(
            _reap(),
            *(
                renew_claim(idempotency_key=KEY, claim_token=claim.claim_token, namespace="default")
                for _ in range(3)
            ),
        )
        await ProcessedCommand.all().delete()
        await row.delete()


async def test_migration_adds_the_heartbeat_column(migrations_dir) -> None:
    conn = Tortoise.get_connection("default")
    await conn.execute_script("ALTER TABLE processed_commands DROP COLUMN heartbeat_at")
    await conn.execute_query(
        "INSERT INTO processed_commands (idempotency_key, namespace, claim_token, result_emitted,"
        " created_at) VALUES ('old', 'default', gen_random_uuid(), false, now())"
    )
    sql = await asyncio.to_thread((migrations_dir / "022_claim_heartbeat.sql").read_text)
    await conn.execute_script(sql)
    assert (await ProcessedCommand.get(idempotency_key="old")).heartbeat_at is not None
