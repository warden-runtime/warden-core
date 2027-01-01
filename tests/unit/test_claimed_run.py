"""A step's work stops when its time runs out or its claim is lost."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from common.agent_adapter import ExecutionStepError, StepResult
from common.messaging.protocols import DeliveryLostError
from common.models import (
    OutboxEvent,
    OutboxStatus,
    ProcessedCommand,
    SagaStepInstance,
    StepStatus,
)
from common.processed_command_claim import renew_claim
from common.processed_command_reap import reap_stale_processed_commands
from common.topics import TOPIC_ORCHESTRATOR_EVENTS, TOPIC_WORKER_COMMANDS
from tests.factories import worker_definition_body
from tests.worker_hydration_helpers import seed_forward_step
from workers import claimed_run
from workers.claimed_run import (
    ClaimLostError,
    HeldClaim,
    StepClosedError,
    run_while_claimed,
)

KEY = "claimed-run"
SPAN = "d" * 16
LONG_AGO = timedelta(hours=2)


@pytest.fixture
def fast_heartbeat(monkeypatch) -> None:
    monkeypatch.setattr(claimed_run, "_stale_after_s", lambda: 0.4)


async def _claim() -> HeldClaim:
    row = await ProcessedCommand.create(idempotency_key=KEY, namespace="default")
    return HeldClaim(
        step_span_id=SPAN, idempotency_key=KEY, claim_token=row.claim_token, namespace="default"
    )


async def _running_step() -> SagaStepInstance:
    await seed_forward_step(
        saga_trace_id="c" * 32,
        step_span_id=SPAN,
        worker="w",
        worker_version="1.0.0",
        prompt_ref="p.j2",
    )
    await SagaStepInstance.filter(span_id=SPAN).update(
        idempotency_key=KEY, status=StepStatus.IN_PROGRESS
    )
    return await SagaStepInstance.get(span_id=SPAN)


class _Work:
    """Never finishes by itself; records whether it was cancelled."""

    def __init__(self) -> None:
        self.cancelled = False

    async def __call__(self) -> StepResult:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("unreachable")


async def test_result_and_errors_pass_through() -> None:
    claim = await _claim()

    async def ok() -> StepResult:
        return StepResult(output={"data": 1})

    async def broken() -> StepResult:
        raise TimeoutError("the tool's own timeout")

    assert (await run_while_claimed(ok, claim=claim, timeout_s=5)).output == {"data": 1}
    with pytest.raises(TimeoutError, match="own timeout"):
        await run_while_claimed(broken, claim=claim, timeout_s=5)


async def test_timeout_cancels_the_work_and_reads_as_a_timeout_to_the_engine() -> None:
    work = _Work()
    with pytest.raises(ExecutionStepError) as caught:
        await run_while_claimed(work, claim=await _claim(), timeout_s=0.05)
    assert work.cancelled
    assert caught.value.code == "STEP_TIMEOUT"
    assert caught.value.error_details["timeout_seconds"] == 0.05


async def test_work_that_ignores_cancellation_is_left_behind(monkeypatch) -> None:
    monkeypatch.setattr(claimed_run, "_STOP_GRACE_S", 0.05)
    release = asyncio.Event()

    async def stubborn() -> StepResult:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        return StepResult(output={})

    with pytest.raises(ExecutionStepError, match="timeout_seconds"):
        await run_while_claimed(stubborn, claim=await _claim(), timeout_s=0.05)
    release.set()


async def test_long_work_keeps_its_claim(fast_heartbeat) -> None:
    claim = await _claim()
    await ProcessedCommand.filter(idempotency_key=KEY).update(
        heartbeat_at=datetime.now(UTC) - LONG_AGO
    )

    async def slow() -> StepResult:
        await asyncio.sleep(0.3)
        assert await reap_stale_processed_commands() == 0
        return StepResult(output={"data": "done"})

    result = await run_while_claimed(slow, claim=claim, timeout_s=5)
    assert result.output == {"data": "done"}


async def test_losing_the_claim_stops_the_work(fast_heartbeat) -> None:
    claim = await _claim()
    work = _Work()
    await ProcessedCommand.filter(idempotency_key=KEY).update(claim_token=uuid.uuid4())
    with pytest.raises(ClaimLostError):
        await run_while_claimed(work, claim=claim, timeout_s=5)
    assert work.cancelled


async def test_failed_renewals_are_tolerated_until_the_claim_could_go_stale(
    fast_heartbeat, monkeypatch
) -> None:
    calls = 0

    async def unreachable_database(**_: object) -> bool:
        nonlocal calls
        calls += 1
        raise ConnectionError("database is down")

    monkeypatch.setattr(claimed_run, "renew_claim", unreachable_database)
    with pytest.raises(ClaimLostError):
        await run_while_claimed(_Work(), claim=await _claim(), timeout_s=5)
    assert calls > 1


async def test_renewal_refreshes_only_the_running_command() -> None:
    claim = await _claim()
    old = datetime.now(UTC) - LONG_AGO
    rows = {}
    for key, status in ((KEY, OutboxStatus.IN_PROGRESS), ("other", OutboxStatus.IN_PROGRESS)):
        row = await OutboxEvent.create(
            namespace="default",
            saga_trace_id="a" * 32,
            step_span_id="b" * 16,
            event_type="DO_STEP",
            destination_topic=TOPIC_WORKER_COMMANDS,
            idempotency_key=key,
            payload={},
            status=status,
        )
        await OutboxEvent.filter(id=row.id).update(updated_at=old)
        rows[key] = row
    assert await claim.renew()
    for row in rows.values():
        await row.refresh_from_db()
    assert rows[KEY].updated_at > old + timedelta(hours=1)
    assert rows["other"].updated_at < old + timedelta(hours=1)
    assert not await renew_claim(idempotency_key=KEY, claim_token=uuid.uuid4(), namespace="default")


async def _handle_step(mocker, *, timeout_seconds: int, run_step) -> list[OutboxEvent]:
    from common.models import ProviderSecret, WorkerDefinition
    from workers.logic import handle_worker_command

    trace_id, span_id = "c" * 32, SPAN
    await seed_forward_step(
        saga_trace_id=trace_id,
        step_span_id=span_id,
        worker="w",
        worker_version="1.0.0",
        prompt_ref="p.j2",
    )
    await SagaStepInstance.filter(span_id=span_id).update(
        timeout_seconds=timeout_seconds, idempotency_key=KEY, status=StepStatus.IN_PROGRESS
    )
    await WorkerDefinition.create(
        namespace="default", name="w", version="1.0.0", body=worker_definition_body(name="w")
    )
    await ProviderSecret.create(namespace="default", provider="openai", api_key="sk-test")
    adapter = mocker.MagicMock()
    adapter.run_step = run_step
    mocker.patch("workers.logic.resolve_adapter", return_value=adapter)
    await handle_worker_command(
        {
            "type": "DO_STEP",
            "namespace": "default",
            "saga_trace_id": trace_id,
            "step_span_id": span_id,
            "worker_name": "w",
            "worker_version": "1.0.0",
            "idempotency_key": KEY,
            "prompt_ref": "p.j2",
            "arguments": {},
            "tool_specs": [],
        }
    )
    return await OutboxEvent.filter(destination_topic=TOPIC_ORCHESTRATOR_EVENTS).all()


async def test_step_over_its_timeout_reports_failure_and_finishes_the_claim(mocker) -> None:
    async def hang(**_: object) -> StepResult:
        return await _Work()()

    events = await _handle_step(mocker, timeout_seconds=1, run_step=hang)
    assert [event.event_type for event in events] == ["STEP_FAILED"]
    assert events[0].payload["error_code"] == "STEP_TIMEOUT"
    assert (await ProcessedCommand.get(idempotency_key=KEY)).result_emitted


async def test_step_that_lost_its_claim_reports_nothing(mocker, fast_heartbeat) -> None:
    successor = uuid.uuid4()

    async def superseded(**_: object) -> StepResult:
        await ProcessedCommand.filter(idempotency_key=KEY).update(claim_token=successor)
        return await _Work()()

    with pytest.raises(DeliveryLostError):
        await _handle_step(mocker, timeout_seconds=30, run_step=superseded)
    assert not await OutboxEvent.filter(destination_topic=TOPIC_ORCHESTRATOR_EVENTS).exists()
    assert (await ProcessedCommand.get(idempotency_key=KEY)).claim_token == successor


async def test_a_call_is_recorded_before_it_is_sent() -> None:
    step = await _running_step()
    assert step.call_sent_at is None
    await (await _claim()).permit_call(may_repeat=False)
    await step.refresh_from_db()
    assert step.call_sent_at is not None


async def _redelivered_after_its_call() -> HeldClaim:
    """A worker sent the call and died; the reaper freed the command and another worker has it."""
    await _running_step()
    await (await _claim()).permit_call(may_repeat=False)
    await ProcessedCommand.filter(idempotency_key=KEY).delete()
    return await _claim()


async def test_a_redelivered_command_does_not_send_its_call_again() -> None:
    claim = await _redelivered_after_its_call()

    async def act() -> StepResult:
        await claim.permit_call(may_repeat=False)
        raise AssertionError("the call was sent twice")

    with pytest.raises(ExecutionStepError) as failure:
        await asyncio.wait_for(run_while_claimed(act, claim=claim, timeout_s=60), 5)
    assert failure.value.code == "CALL_OUTCOME_UNKNOWN"


async def test_a_call_that_may_repeat_is_sent_again() -> None:
    await (await _redelivered_after_its_call()).permit_call(may_repeat=True)


async def test_calls_stop_as_soon_as_the_claim_is_gone() -> None:
    await _running_step()
    claim = await _claim()
    acted = []

    async def act_twice() -> StepResult:
        await claim.permit_call(may_repeat=False)
        acted.append("while held")
        await ProcessedCommand.filter(idempotency_key=KEY).delete()
        await claim.permit_call(may_repeat=False)
        acted.append("after losing it")
        return StepResult(output={})

    # Default windows: nothing here waits for the next scheduled renewal.
    with pytest.raises(ClaimLostError):
        await asyncio.wait_for(run_while_claimed(act_twice, claim=claim, timeout_s=60), 5)
    assert acted == ["while held"]


@pytest.mark.parametrize(
    "closed_by",
    [
        {"status": StepStatus.FAILED},
        {"status": StepStatus.COMPLETED},
        {"idempotency_key": "a-newer-attempt"},
    ],
)
async def test_no_call_leaves_for_a_step_the_engine_closed(closed_by) -> None:
    step = await _running_step()
    claim = await _claim()
    acted = []

    async def act() -> StepResult:
        await SagaStepInstance.filter(span_id=SPAN).update(**closed_by)
        await claim.permit_call(may_repeat=False)
        acted.append("after it was closed")
        return StepResult(output={})

    with pytest.raises(StepClosedError):
        await asyncio.wait_for(run_while_claimed(act, claim=claim, timeout_s=60), 5)
    assert acted == []
    await step.refresh_from_db()
    assert step.call_sent_at is None


async def test_a_closed_step_finishes_its_command_without_a_result(mocker) -> None:
    async def closed_meanwhile(**kwargs: object) -> StepResult:
        del kwargs
        await SagaStepInstance.filter(span_id=SPAN).update(status=StepStatus.FAILED)
        await captured[0].permit_call(may_repeat=False)
        raise AssertionError("unreachable")

    captured: list[HeldClaim] = []

    def capture(**kwargs: object) -> HeldClaim:
        captured.append(HeldClaim(**kwargs))  # type: ignore[arg-type]
        return captured[-1]

    mocker.patch("workers.logic.HeldClaim", side_effect=capture)
    events = await _handle_step(mocker, timeout_seconds=30, run_step=closed_meanwhile)
    assert events == []
    assert (await ProcessedCommand.get(idempotency_key=KEY)).result_emitted
