"""A passing database error in the worker delays a step; it does not strand the saga."""

from __future__ import annotations

from typing import Any

import asyncpg
import pytest
from common.agent_adapter import StepResult
from common.models import OutboxEvent, OutboxStatus, ProcessedCommand, WorkerDefinition
from common.plugins.registry import get_registry
from common.topics import TOPIC_ORCHESTRATOR_EVENTS, TOPIC_WORKER_COMMANDS
from tests.worker_hydration_helpers import seed_forward_step
from workers import logic

pytestmark = pytest.mark.postgres

KEY, TRACE, SPAN = "db-error-step", "a" * 32, "b" * 16


class _Agent:
    runs = 0

    async def run_step(self, **_: Any) -> StepResult:
        self.runs += 1
        return StepResult(output={"data": {"ok": True}})


@pytest.fixture
async def agent(monkeypatch: pytest.MonkeyPatch) -> _Agent:
    agent = _Agent()
    monkeypatch.setattr(logic, "resolve_adapter", lambda **_: agent)
    monkeypatch.setattr(logic, "TRANSIENT_RETRY_DELAYS_S", (0.0, 0.0))
    monkeypatch.setattr(logic, "_REQUEUE_DELAY_S", 0.0)
    await WorkerDefinition.create(
        namespace="default",
        name="w",
        version="1.0.0",
        body={
            "kind": "worker",
            "name": "w",
            "version": "1.0.0",
            "agent": {"url": "http://agent.invalid/"},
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
    return agent


def _fail(monkeypatch: pytest.MonkeyPatch, target: Any, name: str, *, times: int) -> None:
    real, left = getattr(target, name), times

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        nonlocal left
        if left:
            left -= 1
            raise asyncpg.DeadlockDetectedError("deadlock detected")
        return await real(*args, **kwargs)

    monkeypatch.setattr(target, name, flaky)


async def _deliver() -> OutboxStatus:
    """Deliver the command once if it is due, and return its status."""
    consumer = get_registry().messaging.create_consumer(
        TOPIC_WORKER_COMMANDS, "test", logic.handle_worker_command
    )
    await consumer._poll_and_dispatch()
    await consumer._drain_in_flight()
    return (await OutboxEvent.get(idempotency_key=KEY)).status


async def _reported() -> list[str]:
    events = await OutboxEvent.filter(destination_topic=TOPIC_ORCHESTRATOR_EVENTS)
    return [event.event_type for event in events]


async def test_saving_the_result_is_retried_without_running_the_step_again(
    agent, monkeypatch
) -> None:
    _fail(monkeypatch, logic, "_emit_step_completed", times=2)
    assert await _deliver() == OutboxStatus.COMPLETED
    assert (agent.runs, await _reported()) == (1, ["STEP_COMPLETED"])


async def test_result_that_stays_unsaved_leaves_the_command_for_the_reapers(
    agent, monkeypatch
) -> None:
    _fail(monkeypatch, logic, "_emit_step_completed", times=99)
    assert await _deliver() == OutboxStatus.IN_PROGRESS
    assert not (await ProcessedCommand.get(idempotency_key=KEY)).result_emitted
    assert await _reported() == []


async def test_command_that_could_not_be_prepared_is_queued_again(agent, monkeypatch) -> None:
    _fail(monkeypatch, logic, "_record_definition_snapshot", times=1)
    assert await _deliver() == OutboxStatus.PENDING
    assert agent.runs == 0
    assert await _deliver() == OutboxStatus.COMPLETED
    assert (agent.runs, await _reported()) == (1, ["STEP_COMPLETED"])


async def test_command_whose_claim_is_in_doubt_is_left_for_the_reapers(agent, monkeypatch) -> None:
    _fail(monkeypatch, get_registry().worker, "on_command_claimed", times=1)
    assert await _deliver() == OutboxStatus.IN_PROGRESS
    assert agent.runs == 0
