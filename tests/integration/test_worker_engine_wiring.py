"""Engine ↔ worker wiring via outbox with `resolve_adapter` mocked.

Run locally::

    uv run pytest tests/integration -vv --log-cli-level=DEBUG

Only integration-marked tests::

    uv run pytest -m integration -vv

Set breakpoints on `workers.logic.handle_worker_command` or the patched `run_step`.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import DEFAULT, AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from common.agent_adapter import ExecutionStepError
from common.contracts import HumanApprovedOutboxPayload, coerce_saga_ingest_dict
from common.error_codes import ErrorCode
from common.models import (
    OutboxEvent,
    OutboxStatus,
    ProcessedCommand,
    ProcessedIngestEvent,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.topics import TOPIC_ORCHESTRATOR_EVENTS, TOPIC_WORKER_COMMANDS
from engine.api.saga_start import start_saga
from engine.logic import process_saga_event
from engine.recovery import enqueue_compensation_retry, enqueue_step_retry
from engine.recovery_errors import RecoveryConflictError
from workers.logic import handle_worker_command

INTEGRATION_WORKER = "integration-worker"
INTEGRATION_WORKER_VERSION = "1.0.0"
INTEGRATION_SAGA_NAME = "integration-two-step"
INTEGRATION_SAGA_VERSION = "1.0.0"
INTEGRATION_ONE_STEP_FAIL_NAME = "integration-one-step-fail"
INTEGRATION_ONE_STEP_FAIL_VERSION = "1.0.0"
INTEGRATION_HITL_SAGA_NAME = "integration-hitl-two-step"
INTEGRATION_HITL_SAGA_VERSION = "1.0.0"
INTEGRATION_COMP_SAGA_NAME = "integration-comp-two-step"
INTEGRATION_COMP_SAGA_VERSION = "1.0.0"
INTEGRATION_HITL_ONE_STEP_NAME = "integration-hitl-one-step"
INTEGRATION_HITL_ONE_STEP_VERSION = "1.0.0"
INTEGRATION_DIRTY_COMP_SAGA_NAME = "integration-dirty-comp-two-step"
INTEGRATION_DIRTY_COMP_SAGA_VERSION = "1.0.0"

INTEGRATION_PLAIN_STEP = "integration-plain-step"
INTEGRATION_HITL_STEP = "integration-hitl-step"
INTEGRATION_COMP_STEP = "integration-comp-step"


INTEGRATION_UNDO_STEP = "integration-undo-step"


def _plain_step_body(
    *,
    name: str,
    hitl: bool = False,
    compensation: dict | None = None,
) -> dict:
    from tests.factories import step_definition_body

    body = step_definition_body(
        name=name,
        inputs={"message": {"required": True}},
        worker=INTEGRATION_WORKER,
        worker_version=INTEGRATION_WORKER_VERSION,
        prompt="generic-step.j2",
        tools={"allow": []},
        timeout_seconds=600,
    )
    if hitl:
        body["hitl"] = True
        body["hitl_retry_guidance"] = "fix the summary before resubmitting"
    if compensation is not None:
        body["compensation"] = compensation
    return body


def _undo_step_body() -> dict:
    from tests.factories import step_definition_body

    return step_definition_body(
        name=INTEGRATION_UNDO_STEP,
        step_kind="commit",
        inputs={},
        worker=INTEGRATION_WORKER,
        worker_version=INTEGRATION_WORKER_VERSION,
        tools={"allow": [{"name": "undo_tool"}]},
        timeout_seconds=600,
    )


_UNDO_PIN = {"use": INTEGRATION_UNDO_STEP, "version": "1.0.0", "with": {}}


def _use_ref(step_id: str, *, use: str, message: str, hitl: bool | None = None) -> dict:
    ref: dict = {
        "id": step_id,
        "use": use,
        "version": "1.0.0",
        "with": {"message": {"value": message}},
    }
    if hitl is True:
        ref["hitl"] = True
    return ref


TWO_STEP_SAGA_BODY = {
    "kind": "saga",
    "name": INTEGRATION_SAGA_NAME,
    "namespace": "default",
    "version": INTEGRATION_SAGA_VERSION,
    "description": "Integration wiring test",
    "steps": [
        _use_ref("step-1", use=INTEGRATION_PLAIN_STEP, message="integration step one"),
        _use_ref("step-2", use=INTEGRATION_PLAIN_STEP, message="integration step two"),
    ],
}

ONE_STEP_FAIL_SAGA_BODY = {
    "kind": "saga",
    "name": INTEGRATION_ONE_STEP_FAIL_NAME,
    "namespace": "default",
    "version": INTEGRATION_ONE_STEP_FAIL_VERSION,
    "description": "Integration failure-path test",
    "steps": [
        _use_ref("only-step", use=INTEGRATION_PLAIN_STEP, message="integration failure path"),
    ],
}

HITL_TWO_STEP_SAGA_BODY = {
    "kind": "saga",
    "name": INTEGRATION_HITL_SAGA_NAME,
    "namespace": "default",
    "version": INTEGRATION_HITL_SAGA_VERSION,
    "description": "HITL hold then approve",
    "steps": [
        _use_ref("step-1", use=INTEGRATION_HITL_STEP, message="needs review"),
        _use_ref("step-2", use=INTEGRATION_PLAIN_STEP, message="post hitl"),
    ],
}

HITL_ONE_STEP_SAGA_BODY = {
    "kind": "saga",
    "name": INTEGRATION_HITL_ONE_STEP_NAME,
    "namespace": "default",
    "version": INTEGRATION_HITL_ONE_STEP_VERSION,
    "description": "Single HITL gate",
    "steps": [
        _use_ref("only-step", use=INTEGRATION_HITL_STEP, message="reject path"),
    ],
}


def compensating_two_step_saga_body() -> dict:
    return {
        "kind": "saga",
        "name": INTEGRATION_COMP_SAGA_NAME,
        "namespace": "default",
        "version": INTEGRATION_COMP_SAGA_VERSION,
        "description": "Step-two clean failure rolls back step one",
        "steps": [
            _use_ref("step-1", use=INTEGRATION_COMP_STEP, message="First step"),
            _use_ref("step-2", use=INTEGRATION_PLAIN_STEP, message="Second step"),
        ],
    }


def dirty_compensating_two_step_saga_body() -> dict:
    """Both steps carry compensation: dirty failure on step two undoes itself, then step one."""
    return {
        "kind": "saga",
        "name": INTEGRATION_DIRTY_COMP_SAGA_NAME,
        "namespace": "default",
        "version": INTEGRATION_DIRTY_COMP_SAGA_VERSION,
        "description": "Step-two timeout compensates self then prior step",
        "steps": [
            _use_ref("step-1", use=INTEGRATION_COMP_STEP, message="First step"),
            _use_ref("step-2", use=INTEGRATION_COMP_STEP, message="Second step"),
        ],
    }


async def _seed_integration_step_catalog(*, with_compensation: bool = False) -> None:
    from common.models import StepDefinition

    async def _ensure(name: str, body: dict) -> None:
        existing = await StepDefinition.filter(
            namespace="default", name=name, version="1.0.0"
        ).first()
        if existing is None:
            from tests.factories import pin_catalog_step_body

            await StepDefinition.create(
                namespace="default",
                name=name,
                version="1.0.0",
                body=await pin_catalog_step_body(body),
                is_active=True,
            )

    await _ensure(INTEGRATION_PLAIN_STEP, _plain_step_body(name=INTEGRATION_PLAIN_STEP))
    await _ensure(INTEGRATION_HITL_STEP, _plain_step_body(name=INTEGRATION_HITL_STEP, hitl=True))
    if with_compensation:
        await _ensure(INTEGRATION_UNDO_STEP, _undo_step_body())
        await _ensure(
            INTEGRATION_COMP_STEP,
            _plain_step_body(name=INTEGRATION_COMP_STEP, compensation=_UNDO_PIN),
        )


async def latest_outbox(
    trace_id: str,
    event_type: str,
    *,
    step_span_id: str | None = None,
) -> OutboxEvent | None:
    """Most recent outbox row for ``trace_id`` and ``event_type``, optional ``step_span_id``."""
    q = OutboxEvent.filter(saga_trace_id=trace_id, event_type=event_type)
    if step_span_id is not None:
        q = q.filter(step_span_id=step_span_id)
    return await q.order_by("-created_at").first()


def do_step_dict_from_outbox(evt: OutboxEvent) -> dict:
    """Command dict for ``handle_worker_command`` (matches ``DoStepCommand.model_dump``)."""
    return dict(evt.payload)


def step_completed_ingest_from_outbox(evt: OutboxEvent) -> dict:
    """Ingest dict for ``process_saga_event`` (``StepCompletedIngestEvent`` shape)."""
    p = evt.payload
    out = {
        "event_type": "STEP_COMPLETED",
        "saga_trace_id": p["saga_trace_id"],
        "namespace": p["namespace"],
        "step_span_id": p["step_span_id"],
        "output": p["output"],
    }
    if p.get("timing") is not None:
        out["timing"] = p["timing"]
    return out


def step_failed_ingest_from_outbox(evt: OutboxEvent) -> dict:
    """Ingest dict for ``process_saga_event`` (``StepFailedEvent`` / unit-test shapes)."""
    p = evt.payload
    err = p.get("error_details")
    if err is None:
        err = p.get("output")
    out = {
        "event_type": "STEP_FAILED",
        "saga_trace_id": p["saga_trace_id"],
        "namespace": p["namespace"],
        "step_span_id": p["step_span_id"],
        "error_code": p["error_code"],
        "error_details": err,
        "output": p.get("output"),
    }
    if p.get("timing") is not None:
        out["timing"] = p["timing"]
    return out


def step_compensated_ingest_from_outbox(evt: OutboxEvent) -> dict:
    """Ingest dict for ``process_saga_event`` (``StepCompensatedIngestEvent`` shape)."""
    p = evt.payload
    out = {
        "event_type": "STEP_COMPENSATED",
        "saga_trace_id": p["saga_trace_id"],
        "namespace": p["namespace"],
        "step_span_id": p["step_span_id"],
        "output": p.get("output"),
    }
    if p.get("timing") is not None:
        out["timing"] = p["timing"]
    return out


async def bootstrap_running_saga(
    *,
    namespace: str,
    name: str,
    version: str,
) -> tuple[str, list[SagaStepInstance]]:
    """``start_saga`` plus ``SAGA_STARTED`` ingest; returns trace id and ordered steps."""
    trace_id = (
        await start_saga(namespace=namespace, name=name, version=version, input={})
    ).trace_id
    await process_saga_event(
        {
            "event_type": "SAGA_STARTED",
            "saga_trace_id": trace_id,
            "namespace": namespace,
            "step_span_id": None,
        }
    )
    steps = await SagaStepInstance.filter(saga_trace_id=trace_id).order_by("order_index")
    return trace_id, list(steps)


def patch_successful_run_step(mocker, *, outputs: list[dict] | None = None) -> MagicMock:
    """Mock adapter ``run_step`` to return sequential ``outputs`` (default one success)."""
    fake_adapter = MagicMock()
    payloads = outputs or [{"data": {"summary": "ok", "done": True}}]
    call_n = {"n": 0}

    async def _run_step(**kwargs: Any) -> MagicMock:
        await kwargs["context"]["claim"].permit_call(may_repeat=True)
        idx = min(call_n["n"], len(payloads) - 1)
        call_n["n"] += 1
        out = MagicMock()
        out.output = payloads[idx]
        return out

    fake_adapter.run_step = AsyncMock(side_effect=_run_step)
    mocker.patch("workers.logic.resolve_adapter", return_value=fake_adapter)
    return fake_adapter


async def worker_completes_do_step(trace_id: str, do_evt: OutboxEvent) -> OutboxEvent:
    await handle_worker_command(do_step_dict_from_outbox(do_evt))
    sc = await latest_outbox(trace_id, "STEP_COMPLETED", step_span_id=do_evt.step_span_id)
    assert sc is not None
    return sc


async def engine_ingests_step_completed(sc_evt: OutboxEvent) -> None:
    await process_saga_event(step_completed_ingest_from_outbox(sc_evt))


async def worker_runs_compensation_and_ingest(trace_id: str, undo: SagaStepInstance) -> None:
    comp_cmd = await latest_outbox(trace_id, "EXECUTE_COMPENSATION", step_span_id=undo.span_id)
    assert comp_cmd is not None
    await handle_worker_command(do_step_dict_from_outbox(comp_cmd))
    compensated_evt = await latest_outbox(trace_id, "STEP_COMPENSATED", step_span_id=undo.span_id)
    assert compensated_evt is not None
    await process_saga_event(step_compensated_ingest_from_outbox(compensated_evt))


@pytest_asyncio.fixture
async def integration_worker() -> str:
    """Worker definition + provider secret for integration tests."""
    from common.models import ProviderSecret, WorkerDefinition
    from tests.factories import worker_definition_body

    await WorkerDefinition.create(
        namespace="default",
        name=INTEGRATION_WORKER,
        version=INTEGRATION_WORKER_VERSION,
        body=worker_definition_body(
            name=INTEGRATION_WORKER,
            version=INTEGRATION_WORKER_VERSION,
            system_prompt="You are a test assistant.",
        ),
    )
    await ProviderSecret.create(
        id=uuid4(),
        namespace="default",
        provider="openai",
        api_key="sk-fake",
    )
    return INTEGRATION_WORKER


@pytest_asyncio.fixture
async def two_step_saga_definition(integration_worker: str) -> None:
    from common.models import SagaDefinition

    await _seed_integration_step_catalog()
    await SagaDefinition.create(
        namespace="default",
        name=INTEGRATION_SAGA_NAME,
        version=INTEGRATION_SAGA_VERSION,
        body=TWO_STEP_SAGA_BODY,
    )


@pytest_asyncio.fixture
async def one_step_fail_saga_definition(integration_worker: str) -> None:
    from common.models import SagaDefinition

    await _seed_integration_step_catalog()
    await SagaDefinition.create(
        namespace="default",
        name=INTEGRATION_ONE_STEP_FAIL_NAME,
        version=INTEGRATION_ONE_STEP_FAIL_VERSION,
        body=ONE_STEP_FAIL_SAGA_BODY,
    )


@pytest_asyncio.fixture
async def hitl_two_step_saga_definition(integration_worker: str) -> None:
    from common.models import SagaDefinition

    await _seed_integration_step_catalog()
    await SagaDefinition.create(
        namespace="default",
        name=INTEGRATION_HITL_SAGA_NAME,
        version=INTEGRATION_HITL_SAGA_VERSION,
        body=HITL_TWO_STEP_SAGA_BODY,
    )


@pytest_asyncio.fixture
async def compensating_two_step_saga_definition(
    integration_worker: str,
    tmp_path,
    monkeypatch,
) -> None:
    from common.config import get_settings
    from common.models import SagaDefinition

    monkeypatch.setenv("SCHEMAS_ROOT", str(tmp_path))
    get_settings.cache_clear()
    await _seed_integration_step_catalog(with_compensation=True)
    await SagaDefinition.create(
        namespace="default",
        name=INTEGRATION_COMP_SAGA_NAME,
        version=INTEGRATION_COMP_SAGA_VERSION,
        body=compensating_two_step_saga_body(),
    )
    yield
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def hitl_one_step_saga_definition(integration_worker: str) -> None:
    from common.models import SagaDefinition

    await _seed_integration_step_catalog()
    await SagaDefinition.create(
        namespace="default",
        name=INTEGRATION_HITL_ONE_STEP_NAME,
        version=INTEGRATION_HITL_ONE_STEP_VERSION,
        body=HITL_ONE_STEP_SAGA_BODY,
    )


@pytest_asyncio.fixture
async def dirty_compensating_two_step_saga_definition(
    integration_worker: str,
    tmp_path,
    monkeypatch,
) -> None:
    from common.config import get_settings
    from common.models import SagaDefinition

    monkeypatch.setenv("SCHEMAS_ROOT", str(tmp_path))
    get_settings.cache_clear()
    await _seed_integration_step_catalog(with_compensation=True)
    await SagaDefinition.create(
        namespace="default",
        name=INTEGRATION_DIRTY_COMP_SAGA_NAME,
        version=INTEGRATION_DIRTY_COMP_SAGA_VERSION,
        body=dirty_compensating_two_step_saga_body(),
    )
    yield
    get_settings.cache_clear()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_two_step_reason_saga_happy_path(
    mocker,
    two_step_saga_definition: None,
) -> None:
    """start_saga → SAGA_STARTED → DO_STEP → mocked worker → STEP_COMPLETED → … → COMPLETED."""
    trace_id = (
        await start_saga(
            namespace="default",
            name=INTEGRATION_SAGA_NAME,
            version=INTEGRATION_SAGA_VERSION,
            input={},
        )
    ).trace_id

    await process_saga_event(
        {
            "event_type": "SAGA_STARTED",
            "saga_trace_id": trace_id,
            "namespace": "default",
            "step_span_id": None,
        }
    )

    steps = await SagaStepInstance.filter(saga_trace_id=trace_id).order_by("order_index")
    assert len(steps) == 2
    step0, step1 = steps[0], steps[1]

    saga = await SagaInstance.get(trace_id=trace_id)
    assert saga.status == SagaStatus.RUNNING
    assert step0.status == StepStatus.IN_PROGRESS

    do0 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert do0 is not None
    assert do0.payload.get("type") == "DO_STEP"

    fake_adapter = MagicMock()
    call_n = {"n": 0}

    async def _run_step(**_kwargs: object) -> MagicMock:
        call_n["n"] += 1
        out = MagicMock()
        out.output = {"data": {"summary": f"step{call_n['n']}", "done": True}}
        return out

    fake_adapter.run_step = AsyncMock(side_effect=_run_step)
    mocker.patch("workers.logic.resolve_adapter", return_value=fake_adapter)

    await handle_worker_command(do_step_dict_from_outbox(do0))

    sc0 = await latest_outbox(trace_id, "STEP_COMPLETED", step_span_id=step0.span_id)
    assert sc0 is not None

    await process_saga_event(step_completed_ingest_from_outbox(sc0))

    await step0.refresh_from_db()
    await step1.refresh_from_db()
    await saga.refresh_from_db()
    assert step0.status == StepStatus.COMPLETED
    assert step1.status == StepStatus.IN_PROGRESS

    do1 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step1.span_id)
    assert do1 is not None

    await handle_worker_command(do_step_dict_from_outbox(do1))

    sc1 = await latest_outbox(trace_id, "STEP_COMPLETED", step_span_id=step1.span_id)
    assert sc1 is not None

    await process_saga_event(step_completed_ingest_from_outbox(sc1))

    await saga.refresh_from_db()
    await step0.refresh_from_db()
    await step1.refresh_from_db()
    assert saga.status == SagaStatus.COMPLETED
    assert step0.status == StepStatus.COMPLETED
    assert step1.status == StepStatus.COMPLETED

    done = await latest_outbox(trace_id, "SAGA_COMPLETED")
    assert done is not None
    assert done.payload.get("status") == "SAGA_COMPLETED"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_one_step_reason_saga_worker_failure_emits_saga_failed(
    mocker,
    one_step_fail_saga_definition: None,
) -> None:
    """DO_STEP → mocked ``run_step`` raises → STEP_FAILED outbox → engine marks saga FAILED."""
    trace_id = (
        await start_saga(
            namespace="default",
            name=INTEGRATION_ONE_STEP_FAIL_NAME,
            version=INTEGRATION_ONE_STEP_FAIL_VERSION,
            input={},
        )
    ).trace_id

    await process_saga_event(
        {
            "event_type": "SAGA_STARTED",
            "saga_trace_id": trace_id,
            "namespace": "default",
            "step_span_id": None,
        }
    )

    step0 = await SagaStepInstance.filter(saga_trace_id=trace_id).first()
    assert step0 is not None
    saga = await SagaInstance.get(trace_id=trace_id)
    assert step0.status == StepStatus.IN_PROGRESS

    do0 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert do0 is not None

    fake_adapter = MagicMock()
    fake_adapter.run_step = AsyncMock(
        side_effect=ExecutionStepError(
            "adapter rejected",
            code=ErrorCode.TOOL_INVOKE_FAILED,
        )
    )
    mocker.patch("workers.logic.resolve_adapter", return_value=fake_adapter)

    await handle_worker_command(do_step_dict_from_outbox(do0))

    failed_evt = await latest_outbox(trace_id, "STEP_FAILED", step_span_id=step0.span_id)
    assert failed_evt is not None

    await process_saga_event(step_failed_ingest_from_outbox(failed_evt))

    await saga.refresh_from_db()
    await step0.refresh_from_db()
    assert step0.status == StepStatus.FAILED
    assert saga.status == SagaStatus.FAILED

    saga_failed = await latest_outbox(trace_id, "SAGA_FAILED")
    assert saga_failed is not None
    assert saga_failed.payload.get("status") == "SAGA_FAILED"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_hitl_reason_step_hold_approve_then_completes(
    mocker,
    hitl_two_step_saga_definition: None,
) -> None:
    """Worker output held for HITL; approval resumes saga and second step completes."""
    trace_id, (step0, step1) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_HITL_SAGA_NAME,
        version=INTEGRATION_HITL_SAGA_VERSION,
    )
    saga = await SagaInstance.get(trace_id=trace_id)
    patch_successful_run_step(
        mocker,
        outputs=[
            {"data": {"draft": True, "summary": "awaiting review"}},
            {"data": {"summary": "final", "done": True}},
        ],
    )

    do0 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert do0 is not None
    sc0 = await worker_completes_do_step(trace_id, do0)
    await engine_ingests_step_completed(sc0)

    await saga.refresh_from_db()
    await step0.refresh_from_db()
    await step1.refresh_from_db()
    assert saga.status == SagaStatus.AWAITING_HUMAN
    assert step0.status == StepStatus.AWAITING_HUMAN
    assert step0.pending_review_payload == {"data": {"draft": True, "summary": "awaiting review"}}
    assert step1.status == StepStatus.PENDING
    assert await latest_outbox(trace_id, "DO_STEP", step_span_id=step1.span_id) is None

    await process_saga_event(
        {
            "event_type": "HUMAN_APPROVED",
            "saga_trace_id": trace_id,
            "namespace": "default",
            "step_span_id": step0.span_id,
        }
    )

    await step0.refresh_from_db()
    await step1.refresh_from_db()
    await saga.refresh_from_db()
    assert step0.status == StepStatus.COMPLETED
    assert step1.status == StepStatus.IN_PROGRESS
    assert saga.status == SagaStatus.RUNNING

    do1 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step1.span_id)
    assert do1 is not None
    sc1 = await worker_completes_do_step(trace_id, do1)
    await engine_ingests_step_completed(sc1)

    await saga.refresh_from_db()
    assert saga.status == SagaStatus.COMPLETED
    done = await latest_outbox(trace_id, "SAGA_COMPLETED")
    assert done is not None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_hitl_approve_outbox_wire_payload_advances_saga(
    mocker,
    hitl_two_step_saga_definition: None,
) -> None:
    """Full HumanApprovedOutboxPayload wire dict (incl. idempotency_key) must ingest and advance."""
    trace_id, (step0, step1) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_HITL_SAGA_NAME,
        version=INTEGRATION_HITL_SAGA_VERSION,
    )
    saga = await SagaInstance.get(trace_id=trace_id)
    patch_successful_run_step(
        mocker,
        outputs=[
            {"data": {"draft": True, "summary": "awaiting review"}},
            {"data": {"summary": "final", "done": True}},
        ],
    )

    do0 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert do0 is not None
    sc0 = await worker_completes_do_step(trace_id, do0)
    await engine_ingests_step_completed(sc0)

    await saga.refresh_from_db()
    await step0.refresh_from_db()
    assert saga.status == SagaStatus.AWAITING_HUMAN
    assert step0.status == StepStatus.AWAITING_HUMAN

    wire = HumanApprovedOutboxPayload(
        namespace="default",
        saga_trace_id=trace_id,
        step_span_id=step0.span_id,
        idempotency_key=f"human-decision-{trace_id}-{step0.span_id}",
        output=None,
    ).model_dump(mode="json")
    wire["event_type"] = "HUMAN_APPROVED"

    await process_saga_event(coerce_saga_ingest_dict(wire))

    await step0.refresh_from_db()
    await step1.refresh_from_db()
    await saga.refresh_from_db()
    assert step0.status == StepStatus.COMPLETED
    assert step1.status == StepStatus.IN_PROGRESS
    assert saga.status == SagaStatus.RUNNING


@pytest.mark.integration
@pytest.mark.asyncio
async def test_two_step_clean_failure_compensates_via_worker(
    mocker,
    compensating_two_step_saga_definition: None,
) -> None:
    """Step-two clean failure triggers EXECUTE_COMPENSATION; worker undo completes saga."""
    trace_id, (step0, step1) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_COMP_SAGA_NAME,
        version=INTEGRATION_COMP_SAGA_VERSION,
    )
    saga = await SagaInstance.get(trace_id=trace_id)

    fake_adapter = patch_successful_run_step(mocker)
    run_compensation = AsyncMock(
        return_value=MagicMock(output={"refund_id": "rf-1", "data": {"status": "voided"}})
    )
    mocker.patch("workers.logic.run_compensation_step", run_compensation)

    do0 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert do0 is not None
    sc0 = await worker_completes_do_step(trace_id, do0)
    await engine_ingests_step_completed(sc0)

    do1 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step1.span_id)
    assert do1 is not None
    fake_adapter.run_step = AsyncMock(
        side_effect=ExecutionStepError(
            "adapter rejected",
            code=ErrorCode.TOOL_INVOKE_FAILED,
        )
    )

    await handle_worker_command(do_step_dict_from_outbox(do1))
    failed_evt = await latest_outbox(trace_id, "STEP_FAILED", step_span_id=step1.span_id)
    assert failed_evt is not None
    await process_saga_event(step_failed_ingest_from_outbox(failed_evt))

    await saga.refresh_from_db()
    await step0.refresh_from_db()
    await step1.refresh_from_db()
    assert step1.status == StepStatus.FAILED
    assert step0.status == StepStatus.COMPLETED
    assert saga.status == SagaStatus.COMPENSATING

    undo0 = await SagaStepInstance.filter(
        saga_trace_id=trace_id,
        compensates_span_id=step0.span_id,
    ).first()
    assert undo0 is not None
    assert undo0.status == StepStatus.COMPENSATING

    comp_cmd = await latest_outbox(trace_id, "EXECUTE_COMPENSATION", step_span_id=undo0.span_id)
    assert comp_cmd is not None

    await handle_worker_command(do_step_dict_from_outbox(comp_cmd))
    compensated_evt = await latest_outbox(trace_id, "STEP_COMPENSATED", step_span_id=undo0.span_id)
    assert compensated_evt is not None
    await process_saga_event(step_compensated_ingest_from_outbox(compensated_evt))

    await saga.refresh_from_db()
    await undo0.refresh_from_db()
    assert undo0.status == StepStatus.COMPENSATED
    assert saga.status == SagaStatus.COMPENSATED
    saga_compensated = await latest_outbox(trace_id, "SAGA_COMPENSATED")
    assert saga_compensated is not None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_duplicate_do_step_delivery_is_idempotent(
    mocker,
    two_step_saga_definition: None,
) -> None:
    """Redelivered DO_STEP with the same idempotency key does not re-run the adapter."""
    trace_id, (step0, _step1) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_SAGA_NAME,
        version=INTEGRATION_SAGA_VERSION,
    )
    fake_adapter = patch_successful_run_step(mocker)

    do0 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert do0 is not None
    cmd = do_step_dict_from_outbox(do0)

    await handle_worker_command(cmd)
    await handle_worker_command(cmd)

    assert fake_adapter.run_step.await_count == 1
    completed_count = await OutboxEvent.filter(
        saga_trace_id=trace_id,
        event_type="STEP_COMPLETED",
        step_span_id=step0.span_id,
    ).count()
    assert completed_count == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_hitl_retry_requeues_worker_then_completes_after_approval(
    mocker,
    hitl_two_step_saga_definition: None,
) -> None:
    """HUMAN_RETRY re-runs the worker under a new key with guidance, then approve finishes saga."""
    trace_id, (step0, step1) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_HITL_SAGA_NAME,
        version=INTEGRATION_HITL_SAGA_VERSION,
    )
    saga = await SagaInstance.get(trace_id=trace_id)
    fake_adapter = patch_successful_run_step(
        mocker,
        outputs=[
            {"data": {"draft": True, "summary": "first pass"}},
            {"data": {"draft": True, "summary": "second pass"}},
            {"data": {"summary": "final", "done": True}},
        ],
    )

    do0 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert do0 is not None
    sc0 = await worker_completes_do_step(trace_id, do0)
    await engine_ingests_step_completed(sc0)

    await step0.refresh_from_db()
    prior_key = step0.idempotency_key
    assert step0.status == StepStatus.AWAITING_HUMAN
    assert await ProcessedCommand.filter(idempotency_key=prior_key).exists()

    await process_saga_event(
        {
            "event_type": "HUMAN_RETRY",
            "saga_trace_id": trace_id,
            "namespace": "default",
            "step_span_id": step0.span_id,
            "retry_guidance": "please shorten the summary",
        }
    )

    await step0.refresh_from_db()
    await saga.refresh_from_db()
    assert saga.status == SagaStatus.RUNNING
    assert step0.status == StepStatus.IN_PROGRESS
    assert step0.hitl_retry_count == 1
    assert step0.idempotency_key != prior_key
    assert await ProcessedCommand.filter(idempotency_key=prior_key).exists()

    retry_do = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert retry_do is not None
    assert retry_do.payload.get("idempotency_key") == step0.idempotency_key
    hitl_ctx = retry_do.payload.get("arguments", {}).get("_hitl_retry", {})
    assert hitl_ctx.get("attempt") == 1
    assert hitl_ctx.get("guidance") == "please shorten the summary"

    sc_retry = await worker_completes_do_step(trace_id, retry_do)
    await engine_ingests_step_completed(sc_retry)

    await step0.refresh_from_db()
    await saga.refresh_from_db()
    assert step0.status == StepStatus.AWAITING_HUMAN
    assert saga.status == SagaStatus.AWAITING_HUMAN

    await process_saga_event(
        {
            "event_type": "HUMAN_APPROVED",
            "saga_trace_id": trace_id,
            "namespace": "default",
            "step_span_id": step0.span_id,
        }
    )

    do1 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step1.span_id)
    assert do1 is not None
    sc1 = await worker_completes_do_step(trace_id, do1)
    await engine_ingests_step_completed(sc1)

    await saga.refresh_from_db()
    assert saga.status == SagaStatus.COMPLETED
    assert fake_adapter.run_step.await_count == 3


async def _worker_command_count(trace_id: str) -> int:
    return await OutboxEvent.filter(
        saga_trace_id=trace_id,
        event_type__in=["DO_STEP", "DO_COMMIT"],
    ).count()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_hitl_approve_and_retry_race_exactly_one_side_effect(
    mocker,
    hitl_two_step_saga_definition: None,
) -> None:
    """Concurrent HUMAN_APPROVED and HUMAN_RETRY: one wins, the other is dropped at status guard."""
    trace_id, (step0, step1) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_HITL_SAGA_NAME,
        version=INTEGRATION_HITL_SAGA_VERSION,
    )
    saga = await SagaInstance.get(trace_id=trace_id)
    patch_successful_run_step(
        mocker,
        outputs=[{"data": {"draft": True, "summary": "awaiting review"}}],
    )

    do0 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert do0 is not None
    sc0 = await worker_completes_do_step(trace_id, do0)
    await engine_ingests_step_completed(sc0)

    await saga.refresh_from_db()
    await step0.refresh_from_db()
    await step1.refresh_from_db()
    assert saga.status == SagaStatus.AWAITING_HUMAN
    assert step0.status == StepStatus.AWAITING_HUMAN
    assert step1.status == StepStatus.PENDING

    worker_cmds_before = await _worker_command_count(trace_id)
    assert worker_cmds_before == 1

    approved_payload = {
        "event_type": "HUMAN_APPROVED",
        "saga_trace_id": trace_id,
        "namespace": "default",
        "step_span_id": step0.span_id,
    }
    retry_payload = {
        "event_type": "HUMAN_RETRY",
        "saga_trace_id": trace_id,
        "namespace": "default",
        "step_span_id": step0.span_id,
        "retry_guidance": "please shorten the summary",
    }
    results = await asyncio.gather(
        process_saga_event(approved_payload),
        process_saga_event(retry_payload),
        return_exceptions=True,
    )
    assert all(r is None for r in results)

    await saga.refresh_from_db()
    await step0.refresh_from_db()
    await step1.refresh_from_db()

    approve_won = step0.status == StepStatus.COMPLETED
    retry_won = step0.status == StepStatus.IN_PROGRESS and step0.hitl_retry_count == 1
    assert approve_won ^ retry_won

    assert await _worker_command_count(trace_id) == worker_cmds_before + 1

    if approve_won:
        assert saga.status == SagaStatus.RUNNING
        assert step1.status == StepStatus.IN_PROGRESS
        assert await latest_outbox(trace_id, "DO_STEP", step_span_id=step1.span_id) is not None
        step0_do = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
        assert step0_do is not None
        assert step0_do.id == do0.id
        assert step0.hitl_retry_count == 0
    else:
        assert saga.status == SagaStatus.RUNNING
        assert step1.status == StepStatus.PENDING
        retry_do = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
        assert retry_do is not None
        assert retry_do.id != do0.id
        assert retry_do.payload.get("idempotency_key") == step0.idempotency_key

    assert await ProcessedIngestEvent.filter(
        event_dedup_key=f"{trace_id}:HUMAN_APPROVED:{step0.span_id}",
    ).exists()
    assert await ProcessedIngestEvent.filter(
        event_dedup_key=f"{trace_id}:HUMAN_RETRY:{step0.span_id}",
    ).exists()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_hitl_reject_fails_saga_without_compensation(
    mocker,
    hitl_one_step_saga_definition: None,
) -> None:
    """HUMAN_REJECTED on the first step fails the saga cleanly with no rollback."""
    trace_id, (step0,) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_HITL_ONE_STEP_NAME,
        version=INTEGRATION_HITL_ONE_STEP_VERSION,
    )
    saga = await SagaInstance.get(trace_id=trace_id)
    patch_successful_run_step(mocker, outputs=[{"data": {"summary": "review me"}}])

    do0 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert do0 is not None
    sc0 = await worker_completes_do_step(trace_id, do0)
    await engine_ingests_step_completed(sc0)

    await saga.refresh_from_db()
    await step0.refresh_from_db()
    assert saga.status == SagaStatus.AWAITING_HUMAN
    assert step0.status == StepStatus.AWAITING_HUMAN

    await process_saga_event(
        {
            "event_type": "HUMAN_REJECTED",
            "saga_trace_id": trace_id,
            "namespace": "default",
            "step_span_id": step0.span_id,
            "error_details": {"code": "HUMAN_REJECTED", "message": "not acceptable"},
        }
    )

    await saga.refresh_from_db()
    await step0.refresh_from_db()
    assert saga.status == SagaStatus.FAILED
    assert step0.status == StepStatus.FAILED
    assert step0.error_code == "HUMAN_REJECTED"
    assert await latest_outbox(trace_id, "SAGA_FAILED") is not None
    assert await latest_outbox(trace_id, "EXECUTE_COMPENSATION") is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_failure_after_a_call_compensates_self_then_prior_step(
    mocker,
    dirty_compensating_two_step_saga_definition: None,
) -> None:
    """Step-two timeout undoes itself first, then rolls back step one via worker."""
    trace_id, (step0, step1) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_DIRTY_COMP_SAGA_NAME,
        version=INTEGRATION_DIRTY_COMP_SAGA_VERSION,
    )
    saga = await SagaInstance.get(trace_id=trace_id)

    fake_adapter = patch_successful_run_step(mocker)
    run_compensation = AsyncMock(
        return_value=MagicMock(output={"refund_id": "rf-dirty", "data": {"status": "voided"}})
    )
    mocker.patch("workers.logic.run_compensation_step", run_compensation)

    do0 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert do0 is not None
    sc0 = await worker_completes_do_step(trace_id, do0)
    await engine_ingests_step_completed(sc0)

    do1 = await latest_outbox(trace_id, "DO_STEP", step_span_id=step1.span_id)
    assert do1 is not None
    fake_adapter.run_step = AsyncMock(
        side_effect=ExecutionStepError(
            "connection timeout",
            code=ErrorCode.STEP_TIMEOUT,
        )
    )
    await SagaStepInstance.filter(span_id=step1.span_id).update(call_sent_at=datetime.now(UTC))
    await handle_worker_command(do_step_dict_from_outbox(do1))
    failed_evt = await latest_outbox(trace_id, "STEP_FAILED", step_span_id=step1.span_id)
    assert failed_evt is not None
    await process_saga_event(step_failed_ingest_from_outbox(failed_evt))

    await step1.refresh_from_db()
    await step0.refresh_from_db()
    await saga.refresh_from_db()
    assert step1.status == StepStatus.FAILED
    assert step0.status == StepStatus.COMPLETED
    assert saga.status == SagaStatus.COMPENSATING

    undo1 = await SagaStepInstance.filter(
        saga_trace_id=trace_id,
        compensates_span_id=step1.span_id,
    ).first()
    assert undo1 is not None
    assert undo1.status == StepStatus.COMPENSATING

    await worker_runs_compensation_and_ingest(trace_id, undo1)

    await undo1.refresh_from_db()
    await step1.refresh_from_db()
    await step0.refresh_from_db()
    assert undo1.status == StepStatus.COMPENSATED
    assert step1.status == StepStatus.FAILED
    assert step0.status == StepStatus.COMPLETED

    undo0 = await SagaStepInstance.filter(
        saga_trace_id=trace_id,
        compensates_span_id=step0.span_id,
    ).first()
    assert undo0 is not None
    assert undo0.status == StepStatus.COMPENSATING

    await worker_runs_compensation_and_ingest(trace_id, undo0)

    await saga.refresh_from_db()
    await undo0.refresh_from_db()
    assert undo0.status == StepStatus.COMPENSATED
    assert saga.status == SagaStatus.COMPENSATED
    assert await latest_outbox(trace_id, "SAGA_COMPENSATED") is not None
    assert run_compensation.await_count == 2


# --- a finished command is not run again, and retries still work ---


async def _run_worker() -> None:
    """Handle every waiting worker command, settling its row like the consumer does."""
    rows = await OutboxEvent.filter(
        destination_topic=TOPIC_WORKER_COMMANDS, status=OutboxStatus.PENDING
    )
    for row in rows:
        await handle_worker_command(dict(row.payload))
        await OutboxEvent.filter(id=row.id).update(status=OutboxStatus.COMPLETED)


async def _run_engine() -> None:
    while row := (
        await OutboxEvent.filter(
            destination_topic=TOPIC_ORCHESTRATOR_EVENTS, status=OutboxStatus.PENDING
        )
        .order_by("created_at")
        .first()
    ):
        await process_saga_event({**row.payload, "event_type": row.event_type})
        await OutboxEvent.filter(id=row.id).update(status=OutboxStatus.COMPLETED)


def _tool_down() -> ExecutionStepError:
    return ExecutionStepError("tool down", code=ErrorCode.TOOL_INVOKE_FAILED)


async def _saga_with_failing_undo(mocker, *outcomes: object) -> tuple[str, str, AsyncMock]:
    """Trace id, undo span id, and undo mock of a saga whose undo is about to run."""
    adapter = patch_successful_run_step(mocker)
    succeed = adapter.run_step
    adapter.run_step = AsyncMock(side_effect=[DEFAULT, _tool_down()], wraps=succeed)
    undo_call = AsyncMock(side_effect=list(outcomes))
    mocker.patch("workers.logic.run_compensation_step", undo_call)
    trace_id = (
        await start_saga(
            namespace="default",
            name=INTEGRATION_COMP_SAGA_NAME,
            version=INTEGRATION_COMP_SAGA_VERSION,
            input={},
        )
    ).trace_id
    for _ in range(2):
        await _run_engine()
        await _run_worker()
    await _run_engine()
    undo = await SagaStepInstance.get(saga_trace_id=trace_id, compensates_span_id__isnull=False)
    return trace_id, undo.span_id, undo_call


async def _retry_undo(trace_id: str, span_id: str) -> str:
    result = await enqueue_compensation_retry(
        namespace="default", trace_id=trace_id, step_span_id=span_id
    )
    return result["status"]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_failed_command_is_not_run_again_on_redelivery(
    mocker, compensating_two_step_saga_definition: None
) -> None:
    """The worker reported the failure and died before its outbox row was settled."""
    trace_id, (step0, _) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_COMP_SAGA_NAME,
        version=INTEGRATION_COMP_SAGA_VERSION,
    )
    adapter = patch_successful_run_step(mocker)
    adapter.run_step = AsyncMock(side_effect=_tool_down())
    command = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert command is not None
    for _ in range(2):
        await handle_worker_command(do_step_dict_from_outbox(command))
    assert adapter.run_step.await_count == 1
    assert await OutboxEvent.filter(event_type="STEP_FAILED").count() == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_retry_compensation_runs_a_failed_undo_until_it_works(
    mocker, compensating_two_step_saga_definition: None
) -> None:
    ok = MagicMock(output={"data": {"status": "voided"}})
    trace_id, span_id, undo_call = await _saga_with_failing_undo(
        mocker, _tool_down(), _tool_down(), ok
    )
    await _run_worker()
    await _run_engine()
    for attempts in (2, 3):
        undo = await SagaStepInstance.get(span_id=span_id)
        assert undo.status == StepStatus.FAILED
        assert (await SagaInstance.get(trace_id=trace_id)).status == SagaStatus.FAILED
        # As if its call had left: the operator's retry must be allowed to send it again.
        await SagaStepInstance.filter(span_id=span_id).update(call_sent_key=undo.idempotency_key)
        assert await _retry_undo(trace_id, span_id) == "scheduled"
        assert (await SagaStepInstance.get(span_id=span_id)).call_sent_key is None
        await _run_worker()
        await _run_engine()
        assert undo_call.await_count == attempts
    assert (await SagaStepInstance.get(span_id=span_id)).status == StepStatus.COMPENSATED
    assert (await SagaInstance.get(trace_id=trace_id)).status == SagaStatus.COMPENSATED
    # The tool can recognise a repeated undo by its key.
    assert len({c.kwargs["idempotency_key"] for c in undo_call.await_args_list}) == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_retry_compensation_waits_for_a_result_on_its_way(
    mocker, compensating_two_step_saga_definition: None
) -> None:
    """The undo is done and the engine has yet to hear of it: do not undo twice."""
    trace_id, span_id, undo_call = await _saga_with_failing_undo(
        mocker, MagicMock(output={"data": {"status": "voided"}})
    )
    await _run_worker()
    assert await _retry_undo(trace_id, span_id) == "claim_active"
    await _run_worker()
    await _run_engine()
    assert undo_call.await_count == 1
    assert (await SagaInstance.get(trace_id=trace_id)).status == SagaStatus.COMPENSATED


@pytest.mark.integration
@pytest.mark.asyncio
async def test_retry_step_after_a_reported_failure_uses_a_new_command(
    mocker, compensating_two_step_saga_definition: None
) -> None:
    """The engine could not ingest the failure, and the worker's row was put back in the queue."""
    trace_id, (step0, _) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_COMP_SAGA_NAME,
        version=INTEGRATION_COMP_SAGA_VERSION,
    )
    adapter = patch_successful_run_step(mocker)
    ok = MagicMock(output={"data": {"done": True}})
    adapter.run_step = AsyncMock(side_effect=[_tool_down(), ok])
    await OutboxEvent.filter(event_type="SAGA_STARTED").delete()
    command = await latest_outbox(trace_id, "DO_STEP", step_span_id=step0.span_id)
    assert command is not None
    await handle_worker_command(do_step_dict_from_outbox(command))
    retry = {"namespace": "default", "trace_id": trace_id, "step_span_id": step0.span_id}

    assert (await enqueue_step_retry(**retry))["status"] == "claim_active"  # result on its way
    await OutboxEvent.filter(event_type="STEP_FAILED").update(status=OutboxStatus.FAILED)
    assert (await enqueue_step_retry(**retry))["status"] == "scheduled"

    await _run_worker()  # both commands
    assert adapter.run_step.await_count == 2
    await _run_engine()
    assert (await SagaStepInstance.get(span_id=step0.span_id)).status == StepStatus.COMPLETED


@pytest.mark.integration
@pytest.mark.asyncio
async def test_retry_step_repeats_a_sent_commit_only_when_told_to(
    compensating_two_step_saga_definition: None,
) -> None:
    trace_id, (step0, _) = await bootstrap_running_saga(
        namespace="default",
        name=INTEGRATION_COMP_SAGA_NAME,
        version=INTEGRATION_COMP_SAGA_VERSION,
    )
    step = SagaStepInstance.filter(span_id=step0.span_id)
    key = (await step.get()).idempotency_key
    await step.update(step_kind="commit", call_sent_at=datetime.now(UTC), call_sent_key=key)
    await OutboxEvent.filter(event_type="DO_STEP").update(status=OutboxStatus.FAILED)
    retry = {"namespace": "default", "trace_id": trace_id, "step_span_id": step0.span_id}

    with pytest.raises(RecoveryConflictError, match="allow_destructive"):
        await enqueue_step_retry(**retry)
    assert (await step.get()).call_sent_key == key

    assert (await enqueue_step_retry(**retry, allow_destructive=True))["status"] == "requeued"
    row = await step.get()
    assert (row.idempotency_key, row.call_sent_key) == (key, None)
