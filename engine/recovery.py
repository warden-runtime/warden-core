"""Operator-initiated saga step recovery (retry forward step or compensation)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from common.command_specs import slim_tool_specs
from common.compensation import (
    compensation_tool_resource_specs,
    forward_needs_undo,
    undo_spec_from_forward,
)
from common.compensation_context import (
    compensation_parameter_context,
    failure_summary,
    worker_snapshot_for_compensation,
)
from common.contracts import CommandType, DoCompensationCommand, EventType
from common.models import (
    OutboxEvent,
    OutboxStatus,
    ProcessedCommand,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.outbox import emit_saga_event
from common.outbox_reap import stale_outbox_cutoff
from common.outbox_timestamps import utc_now
from common.plugins.registry import get_registry
from common.processed_command_reap import (
    claim_is_stale,
    release_worker_claim_for_retry,
)
from common.schemas.engine_events import AuditEngineEventType
from common.topics import TOPIC_ORCHESTRATOR_EVENTS, TOPIC_WORKER_COMMANDS
from common.utils import coerce_dict, status_value
from common.worker_ref import resolve_worker_from_compensation
from pydantic import ValidationError

if TYPE_CHECKING:
    from common.resource_specs import ResourceSpec
    from tortoise.backends.base.client import BaseDBAsyncClient

from engine.execution_timing import clear_step_timing_fields
from engine.logic import (
    _clear_worker_result_ingest_dedup,
    _reset_step_for_worker_retry,
    fail_saga_at_first_step,
    nothing_to_unwind,
    send_approved_undo,
    trigger_compensation,
    trigger_step,
)
from engine.recovery_errors import (
    RecoveryClaimActiveError,
    RecoveryConflictError,
    RecoveryNotFoundError,
)
from engine.recovery_idempotency import with_operator_recovery_idempotency
from engine.saga_rows import lock_saga
from engine.step_writes import flush_staged, save_fields
from engine.undo_rows import UNDO_NEEDS_APPROVAL, UNDO_VALUES_MISSING, create_engine_undo_row
from engine.utils import resolve_undo_arguments

logger = logging.getLogger(__name__)


def _outbox_row_stale(row: OutboxEvent, *, cutoff: datetime | None = None) -> bool:
    threshold = cutoff if cutoff is not None else stale_outbox_cutoff()
    updated = row.updated_at
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=UTC)
    return updated < threshold


async def _load_saga_step_locked(
    *,
    namespace: str,
    trace_id: str,
    step_span_id: str,
    conn: BaseDBAsyncClient,
) -> tuple[SagaInstance, SagaStepInstance]:
    # State columns only; the blueprint is loaded by the code that needs it (engine.saga_rows).
    saga = await lock_saga(trace_id, namespace=namespace, conn=conn)
    if saga is None:
        raise RecoveryNotFoundError(f"Saga {trace_id} not found.")
    step = (
        await SagaStepInstance.filter(
            span_id=step_span_id,
            saga_trace_id=trace_id,
            namespace=namespace,
        )
        .using_db(conn)
        .select_for_update()
        .first()
    )
    if step is None:
        raise RecoveryNotFoundError(f"Step {step_span_id} not found.")
    return saga, step


_WORKER_RESULT_EVENTS = (
    EventType.STEP_COMPLETED.value,
    EventType.STEP_FAILED.value,
    EventType.STEP_COMPENSATED.value,
    EventType.COMPENSATION_FAILED.value,
)


def _enforce_commit_force_gating(
    *,
    step: SagaStepInstance,
    force: bool,
    allow_destructive: bool,
) -> None:
    if force and step.step_kind == "commit" and not allow_destructive:
        raise RecoveryConflictError(
            "force retry on commit steps requires allow_destructive=true "
            "(risk of duplicate side effects)."
        )


def _enforce_sent_commit_gating(step: SagaStepInstance, *, allow_destructive: bool) -> None:
    if step.step_kind == "commit" and step.call_sent_at is not None and not allow_destructive:
        raise RecoveryConflictError(
            "retry-step on a commit step that already sent its tool call requires "
            "allow_destructive=true (risk of duplicate side effects)."
        )


async def _result_on_its_way(step: SagaStepInstance, *, conn: BaseDBAsyncClient) -> bool:
    """True when the worker reported a result that the engine has yet to ingest."""
    return (
        await OutboxEvent.filter(
            namespace=step.namespace,
            saga_trace_id=step.saga_trace_id,
            step_span_id=step.span_id,
            destination_topic=TOPIC_ORCHESTRATOR_EVENTS,
            event_type__in=_WORKER_RESULT_EVENTS,
            status__in=[OutboxStatus.PENDING, OutboxStatus.IN_PROGRESS],
        )
        .using_db(conn)
        .exists()
    )


async def _command_finished(
    step: SagaStepInstance, *, force: bool, conn: BaseDBAsyncClient
) -> bool:
    """Whether the worker reported a result for the step's current command.

    A finished command is never delivered again, so a retry needs a new one. An abandoned
    claim is released, which lets the same command run again.

    Raises:
        RecoveryClaimActiveError: Not forced, and a worker is still on the command or its
            result is waiting for the engine.
    """
    idempotency_key = step.idempotency_key
    row = await ProcessedCommand.filter(idempotency_key=idempotency_key).using_db(conn).first()
    if row is None:
        return False
    if row.result_emitted:
        awaiting_result = step.status in (StepStatus.IN_PROGRESS, StepStatus.COMPENSATING)
        if awaiting_result and not force and await _result_on_its_way(step, conn=conn):
            raise RecoveryClaimActiveError(idempotency_key=idempotency_key)
        return True
    if claim_is_stale(row) or force:
        await release_worker_claim_for_retry(idempotency_key, conn=conn)
        if force:
            logger.warning(
                "Operator force released ProcessedCommand idempotency_key=%s",
                idempotency_key,
            )
        return False
    raise RecoveryClaimActiveError(idempotency_key=idempotency_key)


async def _requeue_worker_outbox(
    *,
    namespace: str,
    idempotency_key: str,
    conn: BaseDBAsyncClient,
    force: bool,
) -> bool:
    row = (
        await OutboxEvent.filter(
            namespace=namespace,
            destination_topic=TOPIC_WORKER_COMMANDS,
            idempotency_key=idempotency_key,
        )
        .using_db(conn)
        .first()
    )
    if row is None:
        return False
    if row.status == OutboxStatus.PENDING:
        return True
    if row.status == OutboxStatus.FAILED:
        row.status = OutboxStatus.PENDING
        row.updated_at = utc_now()
        await row.save(using_db=conn, update_fields=["status", "updated_at"])
        return True
    if row.status == OutboxStatus.IN_PROGRESS and (force or _outbox_row_stale(row)):
        row.status = OutboxStatus.PENDING
        row.updated_at = utc_now()
        await row.save(using_db=conn, update_fields=["status", "updated_at"])
        return True
    return row.status == OutboxStatus.PENDING


async def _replay_failed_result(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    event_type: EventType,
    conn: BaseDBAsyncClient,
    recovery_kind: str,
    token: str,
    reason: str | None,
    **hook_kwargs: Any,
) -> dict[str, str] | None:
    """Requeue the step's successful worker result if the engine failed to ingest it.

    The work is already done, so its stored result is delivered again instead of running the
    step (and its side effects) a second time. Every retry deletes or rejects earlier results,
    so a ``FAILED`` row belongs to the current attempt. Returns the recovery response, or None
    when there is nothing to replay.
    """
    replayed = (
        await OutboxEvent.filter(
            namespace=saga.namespace,
            saga_trace_id=saga.trace_id,
            step_span_id=step.span_id,
            destination_topic=TOPIC_ORCHESTRATOR_EVENTS,
            event_type=event_type.value,
            status=OutboxStatus.FAILED,
        )
        .using_db(conn)
        .update(status=OutboxStatus.PENDING, updated_at=utc_now())
    )
    if not replayed:
        return None
    logger.info(
        "Replaying stored %s for step %s instead of re-running it",
        event_type.value,
        step.span_id,
    )
    await get_registry().engine.on_operator_recovery_requested(
        saga=saga,
        step=step,
        recovery_kind=recovery_kind,
        conn=conn,
        force=False,
        recovery_token=token,
        reason=reason,
        **hook_kwargs,
    )
    return {
        "status": "requeued",
        "idempotency_key": step.idempotency_key,
        "worker_command_key": step.idempotency_key,
        "recovery_token": token,
    }


async def _replay_step_completed(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    conn: BaseDBAsyncClient,
    force: bool,
    allow_destructive: bool,
    token: str,
    reason: str | None,
) -> dict[str, str] | None:
    """``retry-step``: replay a stored ``STEP_COMPLETED``; ``force`` re-runs the step instead."""
    if force:
        return None
    return await _replay_failed_result(
        saga=saga,
        step=step,
        event_type=EventType.STEP_COMPLETED,
        conn=conn,
        recovery_kind="retry-step",
        token=token,
        reason=reason,
        allow_destructive=allow_destructive,
        prior_idempotency_key=step.idempotency_key,
        new_idempotency_key=step.idempotency_key,
    )


async def _replay_step_compensated(
    *,
    saga: SagaInstance,
    comp_step: SagaStepInstance,
    conn: BaseDBAsyncClient,
    force: bool,
    token: str,
    reason: str | None,
) -> dict[str, str] | None:
    """``retry-compensation``: replay a stored ``STEP_COMPENSATED`` while the undo is open."""
    if (
        force
        or saga.status != SagaStatus.COMPENSATING
        or comp_step.status != StepStatus.COMPENSATING
    ):
        return None
    return await _replay_failed_result(
        saga=saga,
        step=comp_step,
        event_type=EventType.STEP_COMPENSATED,
        conn=conn,
        recovery_kind="retry-compensation",
        token=token,
        reason=reason,
    )


async def _clear_compensation_ingest_dedup(
    saga_trace_id: str,
    step_span_id: str,
    *,
    namespace: str,
    conn: BaseDBAsyncClient,
) -> None:
    """Drop earlier undo results; their keys would hide the results of the retry."""
    from common.models import ProcessedIngestEvent

    keys = [
        f"{saga_trace_id}:{EventType.STEP_COMPENSATED.value}:{step_span_id}",
        f"{saga_trace_id}:{EventType.COMPENSATION_FAILED.value}:{step_span_id}",
    ]
    await ProcessedIngestEvent.filter(event_dedup_key__in=keys).using_db(conn).delete()
    await (
        OutboxEvent.filter(
            namespace=namespace,
            destination_topic=TOPIC_ORCHESTRATOR_EVENTS,
            idempotency_key__in=keys,
        )
        .using_db(conn)
        .delete()
    )


async def _forget_finished_undo_command(
    comp_step: SagaStepInstance, *, conn: BaseDBAsyncClient
) -> None:
    """Make room for a new undo command under the same key.

    The key stays, so that a tool can recognise an undo it has already done. The old command
    goes together with its claim: it must not be delivered beside the new one.
    """
    await (
        OutboxEvent.filter(
            namespace=comp_step.namespace,
            destination_topic=TOPIC_WORKER_COMMANDS,
            idempotency_key=comp_step.idempotency_key,
        )
        .using_db(conn)
        .delete()
    )
    await release_worker_claim_for_retry(comp_step.idempotency_key, conn=conn)


async def _build_compensation_command_for_step(
    *,
    saga: SagaInstance,
    comp_step: SagaStepInstance,
    forward: SagaStepInstance,
) -> DoCompensationCommand:
    stored = comp_step.resolved_arguments if isinstance(comp_step.resolved_arguments, dict) else {}
    if stored:
        resolved_comp_input = dict(stored)
        comp_def = undo_spec_from_forward(forward)
    else:
        comp_def = undo_spec_from_forward(forward)
        resolve_ctx = compensation_parameter_context(
            saga,
            forward,
            undo_span_id=comp_step.span_id,
            idempotency_key=comp_step.idempotency_key,
        )
        # Nothing required can be missing: the undo would not have been scheduled.
        resolved_comp_input, _ = resolve_undo_arguments(comp_def, resolve_ctx)
    comp_worker, comp_worker_version = resolve_worker_from_compensation(
        comp_def,
        forward_worker=forward.worker,
        forward_worker_version=forward.worker_version,
    )
    comp_tool_specs, comp_resource_specs = compensation_tool_resource_specs(comp_def)

    return DoCompensationCommand(
        type=CommandType.EXECUTE_COMPENSATION,
        namespace=saga.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=comp_step.span_id,
        worker_name=comp_worker,
        worker_version=comp_worker_version,
        idempotency_key=comp_step.idempotency_key,
        forward_step_span_id=forward.span_id,
        original_input=resolved_comp_input,
        failure_reason=failure_summary(forward),
        tool_specs=slim_tool_specs(comp_tool_specs),
        resource_specs=cast("list[ResourceSpec]", comp_resource_specs),
        worker_snapshot=worker_snapshot_for_compensation(comp_worker_version),
    )


async def _emit_compensation_retry(
    *,
    saga: SagaInstance,
    comp_step: SagaStepInstance,
    forward: SagaStepInstance,
    conn: BaseDBAsyncClient,
) -> None:
    try:
        command = await _build_compensation_command_for_step(
            saga=saga,
            comp_step=comp_step,
            forward=forward,
        )
    except (ValidationError, ValueError) as exc:
        raise RecoveryConflictError(f"Cannot rebuild compensation command: {exc}") from exc
    await emit_saga_event(
        topic=TOPIC_WORKER_COMMANDS,
        event_type=CommandType.EXECUTE_COMPENSATION.value,
        payload_schema=command,
        conn=conn,
    )


def _assert_step_retryable(saga: SagaInstance, step: SagaStepInstance) -> None:
    if saga.status != SagaStatus.RUNNING:
        raise RecoveryConflictError(
            f"Saga status is {saga.status}; expected RUNNING for retry-step."
        )
    if step.compensates_span_id is not None:
        raise RecoveryConflictError("retry-step applies to forward steps only.")
    if step.status != StepStatus.IN_PROGRESS:
        raise RecoveryConflictError(
            f"Step status is {step.status}; expected IN_PROGRESS for retry-step."
        )


async def _execute_step_retry(
    conn: BaseDBAsyncClient,
    *,
    namespace: str,
    trace_id: str,
    step_span_id: str,
    token: str,
    force: bool,
    allow_destructive: bool,
    reason: str | None,
) -> dict[str, str]:
    saga, step = await _load_saga_step_locked(
        namespace=namespace,
        trace_id=trace_id,
        step_span_id=step_span_id,
        conn=conn,
    )
    _assert_step_retryable(saga, step)

    from common.schemas.saga import is_engine_native_kind

    from engine.child_sagas import try_complete_join

    if is_engine_native_kind(step.step_kind):
        if step.step_kind == "join_sagas":
            await try_complete_join(parent=saga, join_step=step, db_conn=conn)
            await get_registry().engine.on_operator_recovery_requested(
                saga=saga,
                step=step,
                recovery_kind="retry-step",
                conn=conn,
                force=force,
                allow_destructive=allow_destructive,
                recovery_token=token,
                reason=reason,
                prior_idempotency_key=step.idempotency_key,
                new_idempotency_key=step.idempotency_key,
            )
            return {
                "status": "ok",
                "idempotency_key": step.idempotency_key,
                "worker_command_key": step.idempotency_key,
                "recovery_token": token,
            }
        if step.step_kind == "spawn_sagas":
            await trigger_step(
                saga,
                step.forward_seq,
                conn,
                allow_retry_in_progress=True,
            )
            await get_registry().engine.on_operator_recovery_requested(
                saga=saga,
                step=step,
                recovery_kind="retry-step",
                conn=conn,
                force=force,
                allow_destructive=allow_destructive,
                recovery_token=token,
                reason=reason,
                prior_idempotency_key=step.idempotency_key,
                new_idempotency_key=step.idempotency_key,
            )
            return {
                "status": "scheduled",
                "idempotency_key": step.idempotency_key,
                "worker_command_key": step.idempotency_key,
                "recovery_token": token,
            }
        raise RecoveryConflictError(
            f"Unsupported engine-native step kind for retry-step: {step.step_kind!r}"
        )

    _enforce_commit_force_gating(
        step=step,
        force=force,
        allow_destructive=allow_destructive,
    )
    prior_key = step.idempotency_key
    replayed = await _replay_step_completed(
        saga=saga,
        step=step,
        conn=conn,
        force=force,
        allow_destructive=allow_destructive,
        token=token,
        reason=reason,
    )
    if replayed is not None:
        return replayed
    try:
        finished = await _command_finished(step, force=force, conn=conn)
    except RecoveryClaimActiveError:
        return {
            "status": "claim_active",
            "idempotency_key": prior_key,
            "worker_command_key": prior_key,
            "recovery_token": token,
        }
    _enforce_sent_commit_gating(step, allow_destructive=allow_destructive)
    requeued = not finished and await _requeue_worker_outbox(
        namespace=namespace,
        idempotency_key=prior_key,
        conn=conn,
        force=force,
    )
    if requeued:
        step.output_payload = None
        step.error_code = None
        step.error_details = None
        step.pending_review_payload = None
        step.call_sent_key = None  # the operator wants the call sent, again if need be
        clear_step_timing_fields(step)
        await save_fields(
            step,
            conn=conn,
            fields=[
                "output_payload",
                "error_code",
                "error_details",
                "pending_review_payload",
                "call_sent_key",
                "execution_timing",
                "pending_engine_timing",
                "execution_usage",
            ],
        )
        await _clear_worker_result_ingest_dedup(
            trace_id,
            step_span_id,
            namespace=namespace,
            db_conn=conn,
        )
        worker_key = prior_key
    else:
        await _reset_step_for_worker_retry(saga, step, saga.trace_id, db_conn=conn)
        # Same locked instance: trigger_step writes the staged reset with the dispatch.
        await trigger_step(
            saga,
            step.forward_seq,
            conn,
            allow_retry_in_progress=True,
            locked_step=step,
        )
        await flush_staged(step, conn=conn)  # no-op unless dispatch left the reset unwritten
        worker_key = step.idempotency_key
    await get_registry().engine.on_operator_recovery_requested(
        saga=saga,
        step=step,
        recovery_kind="retry-step",
        conn=conn,
        force=force,
        allow_destructive=allow_destructive,
        recovery_token=token,
        reason=reason,
        prior_idempotency_key=prior_key,
        new_idempotency_key=step.idempotency_key,
    )
    status = "requeued" if requeued else "scheduled"
    return {
        "status": status,
        "idempotency_key": worker_key,
        "worker_command_key": worker_key,
        "recovery_token": token,
    }


async def enqueue_step_retry(
    *,
    namespace: str,
    trace_id: str,
    step_span_id: str,
    recovery_token: str | None = None,
    force: bool = False,
    allow_destructive: bool = False,
    reason: str | None = None,
) -> dict[str, str]:
    """Retry a stuck forward step (RUNNING saga, IN_PROGRESS forward step)."""
    token = recovery_token or uuid.uuid4().hex

    async def apply(conn: BaseDBAsyncClient) -> dict[str, str]:
        return await _execute_step_retry(
            conn,
            namespace=namespace,
            trace_id=trace_id,
            step_span_id=step_span_id,
            token=token,
            force=force,
            allow_destructive=allow_destructive,
            reason=reason,
        )

    return await with_operator_recovery_idempotency(
        recovery_token=recovery_token,
        namespace=namespace,
        recovery_kind="retry-step",
        trace_id=trace_id,
        step_span_id=step_span_id,
        force=force,
        allow_destructive=allow_destructive,
        apply=apply,
    )


def _assert_compensation_retryable(saga: SagaInstance, comp_step: SagaStepInstance) -> None:
    if comp_step.compensates_span_id is None:
        raise RecoveryConflictError("retry-compensation applies to compensation steps only.")
    if comp_step.step_kind == "spawn_sagas":
        raise RecoveryConflictError(
            "retry-compensation does not apply to spawn_sagas: the engine completes a spawn's "
            "compensation when its child sagas are terminal."
        )
    if saga.status not in (SagaStatus.COMPENSATING, SagaStatus.FAILED):
        raise RecoveryConflictError(
            f"Saga status is {saga.status}; expected COMPENSATING or FAILED."
        )
    if comp_step.status not in (
        StepStatus.FAILED,
        StepStatus.IN_PROGRESS,
        StepStatus.COMPENSATING,
    ):
        raise RecoveryConflictError(
            f"Step status is {comp_step.status}; expected FAILED, IN_PROGRESS, or COMPENSATING."
        )


async def _execute_compensation_retry(
    conn: BaseDBAsyncClient,
    *,
    namespace: str,
    trace_id: str,
    step_span_id: str,
    token: str,
    force: bool,
    reason: str | None,
) -> dict[str, str]:
    saga, comp_step = await _load_saga_step_locked(
        namespace=namespace,
        trace_id=trace_id,
        step_span_id=step_span_id,
        conn=conn,
    )
    _assert_compensation_retryable(saga, comp_step)
    forward = (
        await SagaStepInstance.filter(
            span_id=comp_step.compensates_span_id,
            saga_trace_id=trace_id,
        )
        .using_db(conn)
        .first()
    )
    if forward is None:
        raise RecoveryNotFoundError("Forward step for compensation not found.")
    replayed = await _replay_step_compensated(
        saga=saga, comp_step=comp_step, conn=conn, force=force, token=token, reason=reason
    )
    if replayed is not None:
        return replayed
    try:
        finished = await _command_finished(comp_step, force=force, conn=conn)
    except RecoveryClaimActiveError:
        return {
            "status": "claim_active",
            "idempotency_key": comp_step.idempotency_key,
            "worker_command_key": comp_step.idempotency_key,
            "recovery_token": token,
        }
    if finished:
        await _forget_finished_undo_command(comp_step, conn=conn)
    if saga.status == SagaStatus.FAILED:
        saga.status = SagaStatus.COMPENSATING
        await save_fields(saga, conn=conn, fields=["status"])
    comp_step.status = StepStatus.COMPENSATING
    comp_step.error_code = None
    comp_step.error_details = None
    comp_step.end_time = None
    comp_step.call_sent_key = None  # the operator wants the undo sent, again if need be
    await save_fields(
        comp_step,
        conn=conn,
        fields=["status", "error_code", "error_details", "end_time", "call_sent_key"],
    )
    await _clear_compensation_ingest_dedup(trace_id, step_span_id, namespace=namespace, conn=conn)
    requeued = await _requeue_worker_outbox(
        namespace=namespace,
        idempotency_key=comp_step.idempotency_key,
        conn=conn,
        force=force,
    )
    if not requeued:
        await _emit_compensation_retry(
            saga=saga,
            comp_step=comp_step,
            forward=forward,
            conn=conn,
        )
    await get_registry().engine.on_operator_recovery_requested(
        saga=saga,
        step=comp_step,
        recovery_kind="retry-compensation",
        conn=conn,
        force=force,
        recovery_token=token,
        reason=reason,
    )
    return {
        "status": "requeued" if requeued else "scheduled",
        "idempotency_key": comp_step.idempotency_key,
        "worker_command_key": comp_step.idempotency_key,
        "recovery_token": token,
    }


async def enqueue_compensation_retry(
    *,
    namespace: str,
    trace_id: str,
    step_span_id: str,
    recovery_token: str | None = None,
    force: bool = False,
    reason: str | None = None,
) -> dict[str, str]:
    """Retry a failed or stuck compensation step."""
    token = recovery_token or uuid.uuid4().hex

    async def apply(conn: BaseDBAsyncClient) -> dict[str, str]:
        return await _execute_compensation_retry(
            conn,
            namespace=namespace,
            trace_id=trace_id,
            step_span_id=step_span_id,
            token=token,
            force=force,
            reason=reason,
        )

    return await with_operator_recovery_idempotency(
        recovery_token=recovery_token,
        namespace=namespace,
        recovery_kind="retry-compensation",
        trace_id=trace_id,
        step_span_id=step_span_id,
        force=force,
        allow_destructive=None,
        apply=apply,
    )


def _assert_awaiting_recovery_forward(
    saga: SagaInstance,
    step: SagaStepInstance,
    *,
    recovery_kind: str,
) -> None:
    if saga.status != SagaStatus.AWAITING_RECOVERY:
        raise RecoveryConflictError(
            f"Saga status is {saga.status}; expected AWAITING_RECOVERY for {recovery_kind}."
        )
    if step.compensates_span_id is not None:
        raise RecoveryConflictError(f"{recovery_kind} applies to forward steps only.")
    if step.status != StepStatus.FAILED:
        raise RecoveryConflictError(
            f"Step status is {step.status}; expected FAILED for {recovery_kind}."
        )


async def _undo_rows_exist(
    saga: SagaInstance, *, conn: BaseDBAsyncClient, forward: SagaStepInstance | None = None
) -> bool:
    """Whether the rollback has dealt with ``forward``, or with any step when that is None."""
    rows = SagaStepInstance.filter(saga_trace_id=saga.trace_id, compensates_span_id__isnull=False)
    if forward is not None:
        rows = rows.filter(compensates_span_id=forward.span_id)
    return await rows.using_db(conn).exists()


async def _failed_undo(
    saga: SagaInstance, forward: SagaStepInstance, *, conn: BaseDBAsyncClient
) -> SagaStepInstance | None:
    """The undo of ``forward`` whose failure ended the rollback, if that is what happened."""
    if saga.status != SagaStatus.FAILED:
        return None
    return (
        await SagaStepInstance.filter(
            saga_trace_id=saga.trace_id,
            compensates_span_id=forward.span_id,
            status=StepStatus.FAILED,
        )
        .using_db(conn)
        .select_for_update()
        .first()
    )


async def _settle_failed_undo(
    undo: SagaStepInstance, *, force: bool, conn: BaseDBAsyncClient
) -> None:
    """Mark the undo ``SKIPPED``. Its error stays on the row, as the reason for it."""
    try:
        await _command_finished(undo, force=force, conn=conn)
    except RecoveryClaimActiveError as exc:
        raise RecoveryConflictError("A worker is still running this undo.") from exc
    await _forget_finished_undo_command(undo, conn=conn)
    undo.status = StepStatus.SKIPPED
    await save_fields(undo, conn=conn, fields=["status"])


async def _skip_undo(
    saga: SagaInstance, step: SagaStepInstance, *, force: bool, conn: BaseDBAsyncClient
) -> None:
    """Record that an operator took care of ``step``, so the walk passes it over."""
    if step.step_kind != "spawn_sagas" and (undo := await _failed_undo(saga, step, conn=conn)):
        await _settle_failed_undo(undo, force=force, conn=conn)
        return
    if saga.status != SagaStatus.AWAITING_RECOVERY:
        raise RecoveryConflictError(
            f"Saga status is {saga.status}; skip_undo needs AWAITING_RECOVERY, or FAILED with a "
            "failed undo of this step."
        )
    if step.compensates_span_id is not None:
        raise RecoveryConflictError("skip_undo applies to forward steps only.")
    if step.step_kind == "spawn_sagas":
        raise RecoveryConflictError("skip_undo does not apply to spawn_sagas.")
    if not forward_needs_undo(step) or await _undo_rows_exist(saga, conn=conn, forward=step):
        raise RecoveryConflictError("This step has no undo left to skip.")
    await create_engine_undo_row(
        saga,
        step,
        status=StepStatus.SKIPPED,
        idempotency_key=f"{step.idempotency_key}:undo-skipped",
        output=None,
        db_conn=conn,
    )


async def _last_forward_seq(saga: SagaInstance, *, conn: BaseDBAsyncClient) -> int:
    last = (
        await SagaStepInstance.filter(saga_trace_id=saga.trace_id, compensates_span_id__isnull=True)
        .using_db(conn)
        .order_by("-forward_seq")
        .first()
        .values_list("forward_seq", flat=True)
    )
    return int(cast("int", last))


_HELD_UNDO_KEYS = {UNDO_VALUES_MISSING, UNDO_NEEDS_APPROVAL}


async def _steps_with_held_undo(
    saga: SagaInstance, *, conn: BaseDBAsyncClient
) -> list[SagaStepInstance]:
    """Steps whose undo was not sent and that no operator has settled yet."""
    rows = await SagaStepInstance.filter(saga_trace_id=saga.trace_id).using_db(conn).all()
    settled = {row.compensates_span_id for row in rows}
    return [
        row
        for row in rows
        if row.span_id not in settled and _HELD_UNDO_KEYS & coerce_dict(row.error_details).keys()
    ]


async def _assert_no_held_undo(saga: SagaInstance, *, conn: BaseDBAsyncClient) -> None:
    """The same rollback would only stop at the same step again."""
    held = await _steps_with_held_undo(saga, conn=conn)
    if not held:
        return
    waiting = f"The rollback is waiting on step {held[0].step_id!r} (span {held[0].span_id}): its"
    if UNDO_NEEDS_APPROVAL in coerce_dict(held[0].error_details):
        raise RecoveryConflictError(
            f"{waiting} undo needs your approval. Run start-compensation on that step with "
            "approve_undo to send it (CLI: --approve-undo), or with skip_undo if you undid the "
            "step by hand (CLI: --skip-undo)."
        )
    raise RecoveryConflictError(
        f"{waiting} undo needs a value that was never saved. Undo that step by hand, then run "
        "start-compensation on it with skip_undo (CLI: --skip-undo)."
    )


async def _assert_undo_awaits_approval(
    saga: SagaInstance, step: SagaStepInstance, *, conn: BaseDBAsyncClient
) -> None:
    if saga.status != SagaStatus.AWAITING_RECOVERY:
        raise RecoveryConflictError(
            f"Saga status is {saga.status}; expected AWAITING_RECOVERY for {_APPROVE_UNDO}."
        )
    held = {row.span_id for row in await _steps_with_held_undo(saga, conn=conn)}
    if step.span_id not in held or UNDO_NEEDS_APPROVAL not in coerce_dict(step.error_details):
        raise RecoveryConflictError("This step has no undo waiting for approval.")


async def _clear_hold(row: SagaStepInstance, *, conn: BaseDBAsyncClient) -> None:
    details = coerce_dict(row.error_details)
    row.error_details = {k: v for k, v in details.items() if k not in _HELD_UNDO_KEYS} or None
    await save_fields(row, conn=conn, fields=["error_details"])


async def _clear_held_undo(saga: SagaInstance, *, conn: BaseDBAsyncClient) -> None:
    """The saga moves forward again, so no undo is waiting for an operator any more."""
    for row in await _steps_with_held_undo(saga, conn=conn):
        await _clear_hold(row, conn=conn)


async def _execute_retry_forward(
    conn: BaseDBAsyncClient,
    *,
    namespace: str,
    trace_id: str,
    step_span_id: str,
    token: str,
    force: bool,
    allow_destructive: bool,
    reason: str | None,
) -> dict[str, str]:
    saga, step = await _load_saga_step_locked(
        namespace=namespace,
        trace_id=trace_id,
        step_span_id=step_span_id,
        conn=conn,
    )
    _assert_awaiting_recovery_forward(saga, step, recovery_kind="retry-forward")
    if await _undo_rows_exist(saga, conn=conn):
        raise RecoveryConflictError(
            "retry-forward is no longer possible: earlier steps of this saga have been undone."
        )
    if step.call_sent_at is not None and not allow_destructive:
        raise RecoveryConflictError(
            "retry-forward on a step that already sent a tool call requires "
            "allow_destructive=true (risk of duplicate side effects)."
        )
    _enforce_commit_force_gating(
        step=step,
        force=force,
        allow_destructive=allow_destructive,
    )
    prior_key = step.idempotency_key
    try:
        await _command_finished(step, force=force, conn=conn)
    except RecoveryClaimActiveError:
        return {
            "status": "claim_active",
            "idempotency_key": prior_key,
            "worker_command_key": prior_key,
            "recovery_token": token,
        }
    step_from_status = step.status
    await _clear_held_undo(saga, conn=conn)
    await _reset_step_for_worker_retry(saga, step, saga.trace_id, db_conn=conn)
    prior_saga_status = saga.status
    saga.status = SagaStatus.RUNNING
    await save_fields(saga, conn=conn, fields=["status"])
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=status_value(prior_saga_status),
        to_status=status_value(SagaStatus.RUNNING),
        conn=conn,
        event_type=AuditEngineEventType.SAGA_RESUMED_FROM_RECOVERY,
        reason="retry_forward",
    )
    # Same locked instance: trigger_step writes the staged reset with the dispatch.
    await trigger_step(
        saga,
        step.forward_seq,
        conn,
        allow_retry_in_progress=True,
        step_start_from_status=step_from_status,
        locked_step=step,
    )
    await flush_staged(step, conn=conn)  # no-op unless dispatch left the reset unwritten
    await get_registry().engine.on_operator_recovery_requested(
        saga=saga,
        step=step,
        recovery_kind="retry-forward",
        conn=conn,
        force=force,
        allow_destructive=allow_destructive,
        recovery_token=token,
        reason=reason,
        prior_idempotency_key=prior_key,
        new_idempotency_key=step.idempotency_key,
    )
    return {
        "status": "scheduled",
        "idempotency_key": step.idempotency_key,
        "worker_command_key": step.idempotency_key,
        "recovery_token": token,
    }


async def enqueue_retry_forward(
    *,
    namespace: str,
    trace_id: str,
    step_span_id: str,
    recovery_token: str | None = None,
    force: bool = False,
    allow_destructive: bool = False,
    reason: str | None = None,
) -> dict[str, str]:
    """Retry a failed forward step while the saga is held at AWAITING_RECOVERY."""
    token = recovery_token or uuid.uuid4().hex

    async def apply(conn: BaseDBAsyncClient) -> dict[str, str]:
        return await _execute_retry_forward(
            conn,
            namespace=namespace,
            trace_id=trace_id,
            step_span_id=step_span_id,
            token=token,
            force=force,
            allow_destructive=allow_destructive,
            reason=reason,
        )

    return await with_operator_recovery_idempotency(
        recovery_token=recovery_token,
        namespace=namespace,
        recovery_kind="retry-forward",
        trace_id=trace_id,
        step_span_id=step_span_id,
        force=force,
        allow_destructive=allow_destructive,
        apply=apply,
    )


_START_COMPENSATION = "start-compensation"
_SKIP_UNDO = "skip-undo"
_APPROVE_UNDO = "approve-undo"


async def _execute_start_compensation(
    conn: BaseDBAsyncClient,
    *,
    namespace: str,
    trace_id: str,
    step_span_id: str,
    token: str,
    force: bool,
    recovery_kind: str,
    reason: str | None,
) -> dict[str, str]:
    saga, step = await _load_saga_step_locked(
        namespace=namespace,
        trace_id=trace_id,
        step_span_id=step_span_id,
        conn=conn,
    )
    start_seq = step.forward_seq
    if recovery_kind == _SKIP_UNDO:
        await _skip_undo(saga, step, force=force, conn=conn)
        start_seq = await _last_forward_seq(saga, conn=conn)
    elif recovery_kind == _APPROVE_UNDO:
        await _assert_undo_awaits_approval(saga, step, conn=conn)
        await _clear_hold(step, conn=conn)
    else:
        if saga.status == SagaStatus.AWAITING_RECOVERY:
            await _assert_no_held_undo(saga, conn=conn)
        _assert_awaiting_recovery_forward(saga, step, recovery_kind=recovery_kind)

    if recovery_kind == _START_COMPENSATION and nothing_to_unwind(step):
        await fail_saga_at_first_step(saga, step, conn, trace_ctx={})
        await get_registry().engine.on_operator_recovery_requested(
            saga=saga,
            step=step,
            recovery_kind=recovery_kind,
            conn=conn,
            force=force,
            recovery_token=token,
            reason=reason,
        )
        return {
            "status": "failed",
            "idempotency_key": step.idempotency_key,
            "worker_command_key": step.idempotency_key,
            "recovery_token": token,
        }

    prior_saga_status = saga.status
    saga.status = SagaStatus.COMPENSATING
    await save_fields(saga, conn=conn, fields=["status"])
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=status_value(prior_saga_status),
        to_status=status_value(SagaStatus.COMPENSATING),
        conn=conn,
        event_type=AuditEngineEventType.SAGA_COMPENSATING,
        reason="start_compensation",
    )
    if recovery_kind == _APPROVE_UNDO:
        await send_approved_undo(saga, step, db_conn=conn)
    else:
        await trigger_compensation(saga, forward_seq=start_seq, db_conn=conn)
    await get_registry().engine.on_operator_recovery_requested(
        saga=saga,
        step=step,
        recovery_kind=recovery_kind,
        conn=conn,
        force=force,
        recovery_token=token,
        reason=reason,
    )
    return {
        "status": "scheduled",
        "idempotency_key": step.idempotency_key,
        "worker_command_key": step.idempotency_key,
        "recovery_token": token,
    }


async def enqueue_start_compensation(
    *,
    namespace: str,
    trace_id: str,
    step_span_id: str,
    recovery_token: str | None = None,
    force: bool = False,
    skip_undo: bool = False,
    approve_undo: bool = False,
    reason: str | None = None,
) -> dict[str, str]:
    """Start compensation from AWAITING_RECOVERY, or go on after a failed undo (``skip_undo``).

    ``approve_undo`` sends the undo of this step that its policy or ``hitl`` held back.
    """
    if skip_undo and approve_undo:
        raise ValueError("skip_undo and approve_undo exclude each other")
    recovery_kind = _START_COMPENSATION
    if skip_undo:
        recovery_kind = _SKIP_UNDO
    elif approve_undo:
        recovery_kind = _APPROVE_UNDO
    token = recovery_token or uuid.uuid4().hex

    async def apply(conn: BaseDBAsyncClient) -> dict[str, str]:
        return await _execute_start_compensation(
            conn,
            namespace=namespace,
            trace_id=trace_id,
            step_span_id=step_span_id,
            token=token,
            force=force,
            recovery_kind=recovery_kind,
            reason=reason,
        )

    return await with_operator_recovery_idempotency(
        recovery_token=recovery_token,
        namespace=namespace,
        recovery_kind=recovery_kind,
        trace_id=trace_id,
        step_span_id=step_span_id,
        force=force,
        allow_destructive=None,
        apply=apply,
    )
