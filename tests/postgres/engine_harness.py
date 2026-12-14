"""Postgres-side harness for driving the engine the way production does (outbox in, outbox out).

``FakeWorker`` answers ``worker-commands`` rows with ``STEP_COMPLETED`` the way
``workers.logic`` does (an ``engine-events`` outbox row), so tests can run whole sagas through
the real engine ingest path — either by calling ``process_saga_event`` directly or through a
real ``PostgresQueueConsumer``.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from common.contracts import SagaEventPayload, StepCompletedEvent
from common.messaging.postgres import _assemble_consumer_payload
from common.models import (
    EventType,
    OutboxEvent,
    OutboxStatus,
    SagaDefinition,
    SagaInstance,
    SagaStatus,
    StepDefinition,
    WorkerDefinition,
)
from common.outbox import emit_saga_event
from common.topics import TOPIC_ORCHESTRATOR_EVENTS, TOPIC_WORKER_COMMANDS
from engine.logic import process_saga_event
from tests.factories import (
    create_saga_with_steps,
    pin_catalog_step_body,
    step_definition_body,
    worker_definition_body,
)

if TYPE_CHECKING:
    from collections.abc import Callable

TERMINAL = frozenset({SagaStatus.COMPLETED, SagaStatus.FAILED, SagaStatus.COMPENSATED})

WORKER = "conc-worker"
STEP = "conc-step"


def row_payload(row: OutboxEvent) -> dict[str, Any]:
    """Consumer handler payload for an outbox row (same assembly as the Postgres consumer)."""
    return _assemble_consumer_payload(
        {
            "payload": row.payload,
            "trace_context": row.trace_context,
            "namespace": row.namespace,
            "saga_trace_id": row.saga_trace_id,
            "step_span_id": row.step_span_id,
            "event_type": row.event_type,
        }
    )


async def pending(topic: str) -> list[OutboxEvent]:
    return await OutboxEvent.filter(destination_topic=topic, status=OutboxStatus.PENDING).order_by(
        "created_at"
    )


async def start_linear_sagas(count: int, *, steps: int) -> list[SagaInstance]:
    """Create ``count`` PENDING sagas and queue their SAGA_STARTED events (like ``start_saga``)."""
    sagas = []
    for _ in range(count):
        saga, _ = await create_saga_with_steps(step_count=steps, status=SagaStatus.PENDING)
        await emit_saga_event(
            topic=TOPIC_ORCHESTRATOR_EVENTS,
            event_type=EventType.SAGA_STARTED.value,
            payload_schema=SagaEventPayload(
                namespace=saga.namespace, saga_trace_id=saga.trace_id, status="PENDING"
            ),
        )
        sagas.append(saga)
    return sagas


async def ingest_pending_concurrently() -> int:
    """Ingest every PENDING engine event at once (no per-saga ordering); returns count."""
    rows = await pending(TOPIC_ORCHESTRATOR_EVENTS)
    if rows:
        await OutboxEvent.filter(id__in=[r.id for r in rows]).update(status=OutboxStatus.COMPLETED)
        await asyncio.gather(*(process_saga_event(row_payload(r)) for r in rows))
    return len(rows)


class FakeWorker:
    """Answers worker commands with STEP_COMPLETED; ``output_for(step_span_id)`` picks output."""

    def __init__(self, output_for: Callable[[str], dict[str, Any]] | None = None) -> None:
        self._output_for = output_for or (lambda _span: {"data": {"ok": True}})
        self.commands_seen: list[str] = []

    async def handle(self, payload: dict[str, Any]) -> None:
        """Handler shape for a ``worker-commands`` consumer."""
        span = str(payload["step_span_id"])
        self.commands_seen.append(span)
        await emit_saga_event(
            topic=TOPIC_ORCHESTRATOR_EVENTS,
            event_type=EventType.STEP_COMPLETED.value,
            payload_schema=StepCompletedEvent(
                namespace=payload["namespace"],
                saga_trace_id=payload["saga_trace_id"],
                step_span_id=span,
                output=self._output_for(span),
            ),
        )

    async def answer_pending(self) -> int:
        rows = await pending(TOPIC_WORKER_COMMANDS)
        if rows:
            await OutboxEvent.filter(id__in=[r.id for r in rows]).update(
                status=OutboxStatus.COMPLETED
            )
            for row in rows:
                await self.handle(row_payload(row))
        return len(rows)


async def deploy_parent_child_definitions(*, children: int) -> None:
    """Worker + one catalog step, a one-step child saga, and a plan → spawn → join parent."""
    await WorkerDefinition.create(
        namespace="default", name=WORKER, version="1.0.0", body=worker_definition_body(name=WORKER)
    )
    await StepDefinition.create(
        namespace="default",
        name=STEP,
        version="1.0.0",
        body=await pin_catalog_step_body(
            step_definition_body(
                name=STEP,
                worker=WORKER,
                prompt="noop.j2",
                tools={"allow": []},
                **{"agent-adapter": "simple", "timeout_seconds": 600},
            )
        ),
    )
    use = {"use": STEP, "version": "1.0.0", "with": {}}
    await SagaDefinition.create(
        namespace="default",
        name="conc-child",
        version="1.0.0",
        body={
            "kind": "saga",
            "name": "conc-child",
            "namespace": "default",
            "version": "1.0.0",
            "steps": [{"id": "done", **use}],
        },
    )
    await SagaDefinition.create(
        namespace="default",
        name="conc-parent",
        version="1.0.0",
        body={
            "kind": "saga",
            "name": "conc-parent",
            "namespace": "default",
            "version": "1.0.0",
            "steps": [
                {"id": "plan", **use},
                {
                    "id": "dispatch",
                    "name": "Dispatch",
                    "kind": "spawn_sagas",
                    "spawn": {
                        "saga_name": "conc-child",
                        "saga_version": "1.0.0",
                        "items_from": "$.steps.plan.output.data.items",
                        "result_from": "$.steps.done.output.data",
                        "max_children": children,
                        "input": {"payload": {"from": "$.item"}},
                    },
                },
                {
                    "id": "await_children",
                    "name": "Await children",
                    "kind": "join_sagas",
                    "join": {"spawn_step_id": "dispatch"},
                },
            ],
        },
    )


def parent_child_outputs(children: int) -> Callable[[str], dict[str, Any]]:
    """Worker output: the parent's ``plan`` emits ``children`` items; every other step is ok."""
    items = [{"id": f"item-{i}"} for i in range(children)]
    return lambda _span: {"data": {"ok": True, "items": items}}
