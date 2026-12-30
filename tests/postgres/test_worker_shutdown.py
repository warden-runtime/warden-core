"""SIGTERM on a real worker process: steps finish within the grace period, or are handed back."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest
from common.models import OutboxEvent, OutboxStatus, ProcessedCommand, WorkerDefinition
from common.topics import TOPIC_ORCHESTRATOR_EVENTS, TOPIC_WORKER_COMMANDS
from tests.worker_hydration_helpers import seed_forward_step

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.postgres

KEY, TRACE, SPAN = "shutdown-step", "a" * 32, "b" * 16
REPLY = b'{"status": "completed", "output": {"approve": true}}'


class _Agent:
    """Answers each request once ``finish`` is set."""

    def __init__(self) -> None:
        self.requested = asyncio.Event()
        self.finish = asyncio.Event()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        self.requested.set()
        await self.finish.wait()
        writer.write(
            b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n%s"
            % (len(REPLY), REPLY)
        )
        await writer.drain()
        writer.close()


@pytest.fixture
async def agent() -> AsyncIterator[_Agent]:
    agent = _Agent()
    server = await asyncio.start_server(agent.serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    await WorkerDefinition.create(
        namespace="default",
        name="w",
        version="1.0.0",
        body={
            "kind": "worker",
            "name": "w",
            "version": "1.0.0",
            "agent": {"url": f"http://127.0.0.1:{port}/"},
        },
    )
    await seed_forward_step(saga_trace_id=TRACE, step_span_id=SPAN, worker="w", tools_allow=[])
    await OutboxEvent.create(
        namespace="default",
        saga_trace_id=TRACE,
        step_span_id=SPAN,
        event_type="DO_STEP",
        destination_topic=TOPIC_WORKER_COMMANDS,
        idempotency_key=KEY,
        payload={
            "type": "DO_STEP",
            "namespace": "default",
            "saga_trace_id": TRACE,
            "step_span_id": SPAN,
            "worker_name": "w",
            "worker_version": "1.0.0",
            "idempotency_key": KEY,
            "prompt_ref": "p.j2",
            "arguments": {},
            "tool_specs": [],
        },
    )
    yield agent
    agent.finish.set()
    server.close()


@asynccontextmanager
async def running_worker(postgres_url: str, *, grace_s: int) -> AsyncIterator[Any]:
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "workers.main",
        env={
            **os.environ,
            "DB_URL": postgres_url,
            "WORKER_SHUTDOWN_GRACE_SECONDS": str(grace_s),
            "WARDEN_GATEWAY_URL": f"http://127.0.0.1:{port}",
            "WARDEN_GATEWAY_HOST": "127.0.0.1",
            "WARDEN_GATEWAY_PORT": str(port),
            "OTEL_SDK_DISABLED": "true",
        },
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def _command() -> OutboxEvent:
    return await OutboxEvent.get(destination_topic=TOPIC_WORKER_COMMANDS)


async def test_running_step_finishes_within_the_grace_period(agent, postgres_url) -> None:
    async with running_worker(postgres_url, grace_s=30) as worker:
        await asyncio.wait_for(agent.requested.wait(), 20)
        worker.send_signal(signal.SIGTERM)
        await asyncio.sleep(0.5)
        assert worker.returncode is None
        agent.finish.set()
        assert await asyncio.wait_for(worker.wait(), 15) == 0
    assert (await _command()).status == OutboxStatus.COMPLETED
    [event] = await OutboxEvent.filter(destination_topic=TOPIC_ORCHESTRATOR_EVENTS)
    assert event.event_type == "STEP_COMPLETED"


@pytest.mark.parametrize(("grace_s", "signals"), [(0, 1), (60, 2)])
async def test_step_that_cannot_finish_goes_to_another_worker(
    agent, postgres_url, grace_s: int, signals: int
) -> None:
    async with running_worker(postgres_url, grace_s=grace_s) as worker:
        await asyncio.wait_for(agent.requested.wait(), 20)
        for _ in range(signals):
            worker.send_signal(signal.SIGTERM)
            await asyncio.sleep(0.3)
        assert await asyncio.wait_for(worker.wait(), 15) == 0
    assert (await _command()).status == OutboxStatus.PENDING
    assert not await ProcessedCommand.filter(idempotency_key=KEY).exists()
    assert not await OutboxEvent.filter(destination_topic=TOPIC_ORCHESTRATOR_EVENTS).exists()

    agent.finish.set()
    async with running_worker(postgres_url, grace_s=30) as successor:
        for _ in range(200):
            if (await _command()).status == OutboxStatus.COMPLETED:
                break
            await asyncio.sleep(0.1)
        successor.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(successor.wait(), 15) == 0
    [event] = await OutboxEvent.filter(destination_topic=TOPIC_ORCHESTRATOR_EVENTS)
    assert event.event_type == "STEP_COMPLETED"
