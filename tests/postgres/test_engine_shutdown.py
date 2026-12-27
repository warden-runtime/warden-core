"""SIGTERM on a real engine process: running events finish, or are handed back at once."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest
from common.models import OutboxEvent, OutboxStatus, SagaInstance, SagaStatus
from common.topics import TOPIC_ORCHESTRATOR_EVENTS
from tests.postgres.engine_harness import start_linear_sagas
from tortoise import Tortoise
from tortoise.transactions import in_transaction

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.postgres


@asynccontextmanager
async def running_engine(postgres_url: str) -> AsyncIterator[Any]:
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "engine.main",
        env={
            **os.environ,
            "DB_URL": postgres_url,
            "ENGINE_API_HOST": "127.0.0.1",
            "ENGINE_API_PORT": str(port),
            "OTEL_SDK_DISABLED": "true",
        },
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def _event_status() -> OutboxStatus:
    event = await OutboxEvent.get(
        destination_topic=TOPIC_ORCHESTRATOR_EVENTS, event_type="SAGA_STARTED"
    )
    return event.status


async def _until_blocked_on_a_lock() -> None:
    for _ in range(200):
        [row] = await Tortoise.get_connection("default").execute_query_dict(
            "SELECT count(*) AS n FROM pg_locks WHERE NOT granted"
        )
        if row["n"]:
            return
        await asyncio.sleep(0.1)
    pytest.fail("the engine never started the event")


@pytest.mark.parametrize("finishes", [True, False])
async def test_event_running_at_sigterm_is_finished_or_handed_back(
    postgres_url: str, finishes: bool
) -> None:
    [saga] = await start_linear_sagas(1, steps=1)
    async with running_engine(postgres_url) as engine:
        async with in_transaction() as conn:
            await SagaInstance.filter(pk=saga.pk).using_db(conn).select_for_update().first()
            await _until_blocked_on_a_lock()
            engine.send_signal(signal.SIGTERM)
            if finishes:
                await asyncio.sleep(0.5)
                assert engine.returncode is None
            else:
                assert await asyncio.wait_for(engine.wait(), 10) == 0
        assert await asyncio.wait_for(engine.wait(), 10) == 0

    await saga.refresh_from_db()
    if finishes:
        assert await _event_status() == OutboxStatus.COMPLETED
        assert saga.status == SagaStatus.RUNNING
    else:
        assert await _event_status() == OutboxStatus.PENDING
        assert saga.status == SagaStatus.PENDING


async def test_idle_engine_exits_promptly(postgres_url: str) -> None:
    await start_linear_sagas(1, steps=1)
    async with running_engine(postgres_url) as engine:
        for _ in range(200):
            if await _event_status() == OutboxStatus.COMPLETED:
                break
            await asyncio.sleep(0.1)
        engine.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(engine.wait(), 5) == 0
