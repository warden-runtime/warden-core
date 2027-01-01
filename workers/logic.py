import asyncio
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, TypeVar

from common.agent_adapter import CompensationResult, StepResult
from common.catalog_errors import CatalogError
from common.contracts import (
    CommandType,
    CompensationFailedEvent,
    DoCommitCommand,
    DoCompensationCommand,
    DoStepCommand,
    EventType,
    StepCompensatedEvent,
    StepCompletedEvent,
    StepFailedResultEvent,
    coerce_worker_command_dict,
)
from common.error_codes import ErrorCode
from common.execution_timing import WorkerTimingAccumulator
from common.execution_usage import (
    WorkerUsageAccumulator,
    effective_max_completion_tokens,
    effective_max_step_tokens,
)
from common.messaging.postgres import TRANSIENT_RETRY_DELAYS_S, is_transient_db_error
from common.messaging.protocols import DeliveryLostError, DeliveryReleasedError
from common.models import ProcessedCommand, ProviderSecret
from common.outbox import emit_saga_event
from common.plugins.context import ExecutionScope
from common.plugins.registry import get_registry
from common.processed_command_claim import (
    ClaimResult,
    log_claim_superseded,
    mark_claim_result_emitted,
)
from common.processed_command_reap import reap_stale_claim_by_key
from common.schemas.worker import WorkerBlueprint, parse_worker_blueprint
from common.storable_json import storable_json
from common.telemetry import trace_boundary
from common.topics import TOPIC_ORCHESTRATOR_EVENTS
from common.worker_ref import assert_worker_snapshot_version, require_worker_definition
from opentelemetry.propagate import inject
from pydantic import ValidationError
from tortoise.backends.base.client import BaseDBAsyncClient
from tortoise.exceptions import IntegrityError
from tortoise.transactions import in_transaction
from workers.adapter_resolver import resolve_adapter
from workers.claimed_run import (
    ClaimLostError,
    HeldClaim,
    StepClosedError,
    run_while_claimed,
)
from workers.step_context import (
    load_forward_step,
    merge_resource_specs,
    merge_skill_specs,
    merge_tool_specs,
)
from workers.tool_steps import run_commit_step, run_compensation_step

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Pause before a command that met a database error is queued again.
_REQUEUE_DELAY_S = 1.0


def _command_type_wire(command_type: Any) -> str:
    return command_type.value if hasattr(command_type, "value") else str(command_type)


def _tool_names_from_specs(tool_specs: list[dict[str, Any]] | None) -> list[str]:
    return [str(s.get("name")) for s in (tool_specs or []) if s.get("name")]


@dataclass(frozen=True)
class _PreparedExecution:
    tool_specs: list[dict[str, Any]]
    resource_specs: list[Any]
    skill_specs: list[dict[str, Any]]
    skills_definition: list[dict[str, Any]]
    output_schema: dict[str, Any] | None
    prompt_template: str | None
    saga_vars: dict[str, Any]
    step_id: str
    timeout_seconds: int
    max_turns: int
    max_step_tokens: int | None
    max_completion_tokens: int | None
    facts_extractors: list[dict[str, Any]]
    agent_adapter: str
    tool_bind_keys: list[str]


async def _prepare_compensation_command(
    cmd: DoCompensationCommand,
    *,
    namespace: str,
    saga_trace_id: str,
    step_span_id: str,
) -> _PreparedExecution:
    """Load the undo commit row and use resolved arguments already on the command."""
    comp_step = await load_forward_step(
        namespace=namespace,
        saga_trace_id=saga_trace_id,
        step_span_id=step_span_id,
    )
    return _PreparedExecution(
        tool_specs=merge_tool_specs(cmd.tool_specs, comp_step.tools_allow),
        resource_specs=merge_resource_specs(cmd.resource_specs, comp_step.resources_allow),
        skill_specs=[],
        skills_definition=[],
        output_schema=None,
        prompt_template=None,
        saga_vars=dict(cmd.original_input or {}),
        step_id=comp_step.step_id,
        timeout_seconds=comp_step.timeout_seconds,
        # Unused on the undo path (dataclass fields shared with forward prepare).
        max_turns=1,
        max_step_tokens=None,
        max_completion_tokens=None,
        facts_extractors=[],
        agent_adapter="react",
        tool_bind_keys=[],
    )


async def _load_do_step_prompt(cmd: DoStepCommand, step: Any) -> str:
    """Return interned prompt text from the step pin (no live PROMPTS_ROOT read)."""
    from common.catalog_artifacts import load_prompt_template

    try:
        return await load_prompt_template(step)
    except ValueError as e:
        raise ValueError(
            f"Step {cmd.step_span_id} has no interned prompt artifact; "
            f"cannot execute reason step: {e}"
        ) from e


async def _skills_definition_from_step(step: Any) -> list[dict[str, Any]]:
    from common.catalog_artifacts import load_skills_definitions

    return await load_skills_definitions(step)


def _facts_extractors_from_step(step: Any) -> list[dict[str, Any]]:
    raw_facts = step.facts_extractors if isinstance(step.facts_extractors, list) else []
    return [entry for entry in raw_facts if isinstance(entry, dict)]


async def _prepare_forward_command(
    cmd: DoStepCommand | DoCommitCommand,
    *,
    namespace: str,
    saga_trace_id: str,
    step_span_id: str,
) -> _PreparedExecution:
    step = await load_forward_step(
        namespace=namespace,
        saga_trace_id=saga_trace_id,
        step_span_id=step_span_id,
    )
    prompt_template: str | None = None
    if isinstance(cmd, DoStepCommand):
        prompt_template = await _load_do_step_prompt(cmd, step)
    from common.catalog_artifacts import load_output_schema_for_step

    output_schema = await load_output_schema_for_step(step)
    skill_wire = getattr(cmd, "skill_specs", None) if isinstance(cmd, DoStepCommand) else None
    skill_full = getattr(step, "skills_allow", None)
    skills_definition = (
        await _skills_definition_from_step(step) if isinstance(cmd, DoStepCommand) else []
    )
    return _PreparedExecution(
        tool_specs=merge_tool_specs(cmd.tool_specs, step.tools_allow),
        resource_specs=merge_resource_specs(cmd.resource_specs, step.resources_allow),
        skill_specs=merge_skill_specs(skill_wire, skill_full),
        skills_definition=skills_definition,
        output_schema=output_schema,
        prompt_template=prompt_template,
        saga_vars=dict(cmd.arguments or {}),
        step_id=step.step_id,
        timeout_seconds=step.timeout_seconds,
        max_turns=step.max_turns,
        max_step_tokens=getattr(step, "max_step_tokens", None),
        max_completion_tokens=getattr(step, "max_completion_tokens", None),
        facts_extractors=_facts_extractors_from_step(step),
        agent_adapter=str(getattr(step, "agent_adapter", None) or "react"),
        tool_bind_keys=list(getattr(step, "tools_bind", None) or []),
    )


async def _prepare_worker_command(
    cmd: DoStepCommand | DoCommitCommand | DoCompensationCommand,
    *,
    namespace: str,
    saga_trace_id: str,
    step_span_id: str,
) -> _PreparedExecution:
    if isinstance(cmd, DoCompensationCommand):
        return await _prepare_compensation_command(
            cmd,
            namespace=namespace,
            saga_trace_id=saga_trace_id,
            step_span_id=step_span_id,
        )
    return await _prepare_forward_command(
        cmd,
        namespace=namespace,
        saga_trace_id=saga_trace_id,
        step_span_id=step_span_id,
    )


def _validation_rejection_detail(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "schema validation failed"
    first = errors[0]
    loc = ".".join(str(part) for part in first.get("loc", ()))
    msg = str(first.get("msg", "invalid"))
    summary = f"{len(errors)} error(s); first at {loc}: {msg}"
    return summary[:512]


def _build_execution_scope(
    *,
    namespace: str,
    saga_trace_id: str,
    step_span_id: str,
    idempotency_key: str,
    command_type: Any,
    worker_name: str,
    worker_version: str,
    trace_context: dict[str, Any],
) -> ExecutionScope:
    return ExecutionScope(
        namespace=namespace,
        trace_id=saga_trace_id,
        step_span_id=step_span_id,
        idempotency_key=idempotency_key,
        command_type=_command_type_wire(command_type),
        worker_name=worker_name,
        worker_version=worker_version,
        trace_context=trace_context,
    )


async def _claim_idempotency_key(
    *,
    idempotency_key: str,
    namespace: str,
    scope: ExecutionScope,
) -> ClaimResult:
    """Insert ProcessedCommand and command-claim audit. Returns ClaimResult."""
    handler_started_at = datetime.now(UTC)
    for attempt in range(2):
        claim_token = uuid.uuid4()
        try:
            async with in_transaction() as conn:
                await ProcessedCommand.create(
                    idempotency_key=idempotency_key,
                    namespace=namespace,
                    claim_token=claim_token,
                    result_emitted=False,
                    using_db=conn,
                )
                await get_registry().worker.on_command_claimed(
                    scope=scope,
                    conn=conn,
                )
            return ClaimResult(
                claimed=True,
                claim_token=claim_token,
                handler_started_at=handler_started_at,
            )
        except IntegrityError:
            if attempt == 0 and await reap_stale_claim_by_key(idempotency_key):
                continue
            logger.info(
                "Skipping duplicate command (idempotency_key=%s) for step %s",
                idempotency_key,
                scope.step_span_id,
            )
            return ClaimResult(claimed=False)
    return ClaimResult(claimed=False)


async def _record_definition_snapshot(
    *,
    scope: ExecutionScope,
    worker_definition: WorkerBlueprint,
    tool_names_requested: list[str],
) -> None:
    """Persist worker definition snapshot after command prepare (winner path only)."""
    async with in_transaction() as conn:
        await get_registry().worker.on_definition_snapshot(
            scope=scope,
            worker_definition=worker_definition,
            conn=conn,
            tool_names_requested=tool_names_requested,
        )


async def _emit_step_completed(
    conn: BaseDBAsyncClient,
    *,
    namespace: str,
    saga_trace_id: str,
    step_span_id: str,
    output: dict[str, Any],
    timing: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
) -> None:
    event = StepCompletedEvent(
        namespace=namespace,
        saga_trace_id=saga_trace_id,
        step_span_id=step_span_id,
        output=output,
        timing=timing,
        usage=usage,
    )
    await emit_saga_event(
        topic=TOPIC_ORCHESTRATOR_EVENTS,
        event_type=EventType.STEP_COMPLETED.value,
        payload_schema=event,
        conn=conn,
    )


def _describe_failure(
    exc: Exception, *, generic_error_code: ErrorCode
) -> tuple[ErrorCode, dict[str, Any]]:
    """Error code and details to report for whatever ended the step."""
    from common.utils import format_exception_chain, unwrap_execution_step_error

    step_error = unwrap_execution_step_error(exc)
    if step_error is not None:
        return step_error.code, step_error.error_details
    return generic_error_code, {"message": format_exception_chain(exc)}


def _log_stopped_after_lost_claim(
    idempotency_key: str, claim_token: uuid.UUID, handler_started_at: datetime
) -> None:
    log_claim_superseded(
        idempotency_key=idempotency_key,
        claim_token=claim_token,
        handler_started_at=handler_started_at,
        claim_created_at=None,
    )


async def _run_forward_command(
    *,
    run: Callable[[], Awaitable[StepResult]],
    scope: ExecutionScope,
    worker_definition: WorkerBlueprint,
    idempotency_key: str,
    claim_token: uuid.UUID,
    handler_started_at: datetime,
    namespace: str,
    saga_trace_id: str,
    step_span_id: str,
    failure_log_prefix: str,
    generic_error_code: ErrorCode,
    success_log_message: str,
    timing_acc: WorkerTimingAccumulator,
    usage_acc: WorkerUsageAccumulator,
) -> None:
    try:
        result = await run()
    except ClaimLostError:
        _log_stopped_after_lost_claim(idempotency_key, claim_token, handler_started_at)
        raise
    except StepClosedError:
        raise
    except Exception as e:
        logger.exception("%s failed: %s", failure_log_prefix, e)
        wire_timing = timing_acc.to_wire() or None
        wire_usage = usage_acc.to_wire() or None
        error_code, output = _describe_failure(e, generic_error_code=generic_error_code)
        await _finalize_failure(
            scope=scope,
            worker_definition=worker_definition,
            idempotency_key=idempotency_key,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            namespace=namespace,
            saga_trace_id=saga_trace_id,
            step_span_id=step_span_id,
            event_type=EventType.STEP_FAILED,
            output=output,
            error_code=error_code,
            timing=wire_timing,
            usage=wire_usage,
        )
    else:
        wire_timing = timing_acc.to_wire() or None
        wire_usage = usage_acc.to_wire() or None
        output = storable_json(result.output)
        saved = await _finalize_success(
            scope=scope,
            worker_definition=worker_definition,
            idempotency_key=idempotency_key,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            result_event_type=EventType.STEP_COMPLETED.value,
            output=output,
            failure_event_type=EventType.STEP_FAILED,
            emit=lambda active_conn: _emit_step_completed(
                active_conn,
                namespace=namespace,
                saga_trace_id=saga_trace_id,
                step_span_id=step_span_id,
                output=output,
                timing=wire_timing,
                usage=wire_usage,
            ),
            timing=wire_timing,
            usage=wire_usage,
        )
        if saved:
            logger.info(success_log_message, step_span_id)


async def _run_compensation_command(
    *,
    run: Callable[[], Awaitable[CompensationResult]],
    scope: ExecutionScope,
    worker_definition: WorkerBlueprint,
    idempotency_key: str,
    claim_token: uuid.UUID,
    handler_started_at: datetime,
    namespace: str,
    saga_trace_id: str,
    step_span_id: str,
    timing_acc: WorkerTimingAccumulator,
    usage_acc: WorkerUsageAccumulator,
) -> None:
    try:
        result = await run()
    except ClaimLostError:
        _log_stopped_after_lost_claim(idempotency_key, claim_token, handler_started_at)
        raise
    except StepClosedError:
        raise
    except Exception as e:
        logger.exception("Compensation failed: %s", e)
        wire_timing = timing_acc.to_wire() or None
        wire_usage = usage_acc.to_wire() or None
        error_code, output = _describe_failure(e, generic_error_code=ErrorCode.COMPENSATION_FAILED)
        await _finalize_failure(
            scope=scope,
            worker_definition=worker_definition,
            idempotency_key=idempotency_key,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            namespace=namespace,
            saga_trace_id=saga_trace_id,
            step_span_id=step_span_id,
            event_type=EventType.COMPENSATION_FAILED,
            output=output,
            error_code=error_code,
            timing=wire_timing,
            usage=wire_usage,
        )
        logger.warning("Reported COMPENSATION_FAILED for step %s", step_span_id)
    else:
        wire_timing = timing_acc.to_wire() or None
        wire_usage = usage_acc.to_wire() or None
        output = storable_json(result.output)

        async def _emit_compensated(active_conn: BaseDBAsyncClient) -> None:
            await report_result(
                namespace=namespace,
                trace_id=saga_trace_id,
                span_id=step_span_id,
                event_type=EventType.STEP_COMPENSATED,
                output=output,
                timing=wire_timing,
                usage=wire_usage,
                conn=active_conn,
            )

        await _finalize_success(
            scope=scope,
            worker_definition=worker_definition,
            idempotency_key=idempotency_key,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            result_event_type=EventType.STEP_COMPENSATED.value,
            output=output,
            failure_event_type=EventType.COMPENSATION_FAILED,
            emit=_emit_compensated,
            timing=wire_timing,
            usage=wire_usage,
        )


async def _save(write: Callable[[BaseDBAsyncClient], Awaitable[None]]) -> None:
    """Run ``write`` in a transaction, again after a transient database error.

    The step has run, so its result is worth waiting for. ``write`` starts by finishing the
    claim, so it cannot take effect twice.

    Raises:
        DeliveryLostError: The database stayed unavailable. The command is left for the reapers.
    """
    for delay in (*TRANSIENT_RETRY_DELAYS_S, None):
        try:
            async with in_transaction() as conn:
                await write(conn)
            return
        except Exception as exc:
            if not is_transient_db_error(exc):
                raise
            if delay is None:
                raise DeliveryLostError("could not save the result") from exc
            logger.warning("Could not save the result, retrying in %.2fs: %r", delay, exc)
            await asyncio.sleep(delay)


async def _finalize_success(
    *,
    scope: ExecutionScope,
    worker_definition: WorkerBlueprint,
    idempotency_key: str,
    claim_token: uuid.UUID,
    handler_started_at: datetime,
    result_event_type: str,
    output: dict[str, Any] | None,
    failure_event_type: EventType,
    emit: Callable[[BaseDBAsyncClient], Awaitable[None]],
    timing: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
) -> bool:
    """Save the result; if that is impossible, report a failure so the saga does not wait forever.

    Returns whether the result was saved.
    """

    async def _write(active_conn: BaseDBAsyncClient) -> None:
        if not await mark_claim_result_emitted(
            idempotency_key=idempotency_key,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            conn=active_conn,
        ):
            raise ClaimLostError(idempotency_key)
        await emit(active_conn)
        await get_registry().worker.on_execution_completed(
            scope=scope,
            conn=active_conn,
            worker_definition=worker_definition,
        )
        await get_registry().worker.on_result_emitted(
            scope=scope,
            output=output,
            conn=active_conn,
            worker_definition=worker_definition,
            result_event_type=result_event_type,
        )

    try:
        await _save(_write)
    except DeliveryLostError:
        raise
    except Exception as exc:
        logger.exception("Could not save the result of step %s", scope.step_span_id)
        message = f"The step ran, but its result could not be saved ({type(exc).__name__})."
        await _finalize_failure(
            scope=scope,
            worker_definition=worker_definition,
            idempotency_key=idempotency_key,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            namespace=scope.namespace,
            saga_trace_id=scope.trace_id,
            step_span_id=scope.step_span_id,
            event_type=failure_event_type,
            output={"message": message},
            error_code=ErrorCode.RESULT_NOT_SAVED,
            timing=timing,
            usage=usage,
        )
        return False
    return True


async def _finalize_adapter_resolution_failure(
    *,
    scope: ExecutionScope,
    worker_definition: WorkerBlueprint | None,
    idempotency_key: str,
    claim_token: uuid.UUID,
    handler_started_at: datetime,
    namespace: str,
    saga_trace_id: str,
    step_span_id: str,
    error: str,
) -> None:
    """Report STEP_FAILED when adapter resolution fails after idempotency claim (one transaction)."""
    async with in_transaction() as conn:
        await _finalize_failure(
            scope=scope,
            worker_definition=worker_definition,
            idempotency_key=idempotency_key,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            namespace=namespace,
            saga_trace_id=saga_trace_id,
            step_span_id=step_span_id,
            event_type=EventType.STEP_FAILED,
            output={"message": error},
            error_code=ErrorCode.ADAPTER_RESOLUTION_FAILED,
            conn=conn,
        )


async def _finalize_worker_config_load_failure(
    *,
    cmd: DoStepCommand | DoCommitCommand | DoCompensationCommand,
    command_type: Any,
    error: str,
    trace_context: dict[str, Any],
    claim_token: uuid.UUID,
    handler_started_at: datetime,
    error_code: ErrorCode = ErrorCode.WORKER_CONFIG_LOAD_FAILED,
) -> None:
    """Notify engine and audit when worker definition/secret cannot be loaded."""
    result_event = (
        EventType.COMPENSATION_FAILED
        if isinstance(cmd, DoCompensationCommand)
        else EventType.STEP_FAILED
    )
    scope = _build_execution_scope(
        namespace=str(cmd.namespace),
        saga_trace_id=cmd.saga_trace_id,
        step_span_id=cmd.step_span_id,
        idempotency_key=cmd.idempotency_key,
        command_type=command_type,
        worker_name=str(cmd.worker_name),
        worker_version=str(cmd.worker_version),
        trace_context=trace_context,
    )
    detail = error[:512]
    failure_output = {"message": detail}
    raw = cmd.model_dump(mode="json")
    async with in_transaction() as conn:
        await get_registry().worker.on_command_rejected(
            scope=None,
            reason=detail,
            conn=conn,
            raw_command=raw,
            rejection_code=error_code,
            detail=detail,
        )
        await _finalize_failure(
            scope=scope,
            worker_definition=None,
            idempotency_key=cmd.idempotency_key,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            namespace=str(cmd.namespace),
            saga_trace_id=cmd.saga_trace_id,
            step_span_id=cmd.step_span_id,
            event_type=result_event,
            output=failure_output,
            error_code=error_code,
            conn=conn,
        )


async def _finalize_failure(
    *,
    scope: ExecutionScope,
    worker_definition: WorkerBlueprint | None,
    idempotency_key: str,
    claim_token: uuid.UUID,
    handler_started_at: datetime,
    namespace: str,
    saga_trace_id: str,
    step_span_id: str,
    event_type: EventType,
    output: dict[str, Any],
    error_code: ErrorCode,
    timing: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
    conn: BaseDBAsyncClient | None = None,
) -> None:
    output = storable_json(output)

    async def _write(active_conn: BaseDBAsyncClient) -> None:
        # Finished, like a success: a redelivery must not run the step again.
        if not await mark_claim_result_emitted(
            idempotency_key=idempotency_key,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            conn=active_conn,
        ):
            raise ClaimLostError(idempotency_key)
        await report_result(
            namespace=namespace,
            trace_id=saga_trace_id,
            span_id=step_span_id,
            event_type=event_type,
            output=output,
            error_code=error_code,
            timing=timing,
            usage=usage,
            conn=active_conn,
        )
        await get_registry().worker.on_execution_failed(
            scope=scope,
            conn=active_conn,
            worker_definition=worker_definition,
            error_code=error_code,
        )
        await get_registry().worker.on_result_emitted(
            scope=scope,
            output=output,
            conn=active_conn,
            worker_definition=worker_definition,
            result_event_type=event_type.value,
        )

    if conn is not None:
        await _write(conn)
    else:
        await _save(_write)


@dataclass(frozen=True)
class _WorkerCommandExecution:
    cmd: DoStepCommand | DoCommitCommand | DoCompensationCommand
    command_type: CommandType
    adapter: Any
    prepared: _PreparedExecution
    worker_definition: WorkerBlueprint
    injection_context: dict[str, Any]
    scope: ExecutionScope
    idempotency_key: str
    claim_token: uuid.UUID
    claim: HeldClaim
    handler_started_at: datetime
    namespace: str
    saga_trace_id: str
    step_span_id: str
    timing_acc: WorkerTimingAccumulator
    usage_acc: WorkerUsageAccumulator

    async def run_guarded(self, run: Callable[[], Awaitable[T]]) -> T:
        """Run the step's work under its timeout, for as long as this worker owns it."""
        return await run_while_claimed(
            run,
            claim=self.claim,
            timeout_s=self.prepared.timeout_seconds,
        )


async def _prepare_worker_command_execution(
    raw_command: dict[str, Any],
) -> _WorkerCommandExecution | None:
    parsed = await _parse_worker_command(raw_command)
    if parsed is None:
        return None
    cmd, command_type = parsed

    saga_trace_id = cmd.saga_trace_id
    step_span_id = cmd.step_span_id
    namespace = str(cmd.namespace)
    worker_name = str(cmd.worker_name)
    worker_version = str(cmd.worker_version)
    idempotency_key = cmd.idempotency_key

    headers_to_pass = {
        "X-Saga-Trace-Id": saga_trace_id,
        "X-Step-Span-Id": step_span_id,
        "Idempotency-Key": idempotency_key,
        "X-Command-Type": _command_type_wire(command_type),
    }
    inject(headers_to_pass)
    trace_context = {"headers": dict(headers_to_pass)}

    scope = _build_execution_scope(
        namespace=namespace,
        saga_trace_id=saga_trace_id,
        step_span_id=step_span_id,
        idempotency_key=idempotency_key,
        command_type=command_type,
        worker_name=worker_name,
        worker_version=worker_version,
        trace_context=trace_context,
    )

    try:
        result = await _claim_idempotency_key(
            idempotency_key=idempotency_key,
            namespace=namespace,
            scope=scope,
        )
    except Exception as exc:
        if not is_transient_db_error(exc):
            raise
        # The claim may exist all the same, so only the reapers can clear it.
        raise DeliveryLostError(idempotency_key) from exc
    if not result.claimed:
        return None
    if result.claim_token is None or result.handler_started_at is None:
        logger.error("Claim succeeded but missing claim_token or handler_started_at")
        return None
    claim = HeldClaim(
        step_span_id=step_span_id,
        idempotency_key=idempotency_key,
        claim_token=result.claim_token,
        namespace=namespace,
    )
    try:
        return await _prepare_claimed_command(
            cmd,
            command_type,
            claim=claim,
            handler_started_at=result.handler_started_at,
            headers=headers_to_pass,
        )
    except asyncio.CancelledError:
        await _hand_back(claim, reason="shutdown")
        raise
    except Exception as exc:
        if not is_transient_db_error(exc):
            raise
        logger.warning("Could not prepare step %s: %r", step_span_id, exc)
        await asyncio.sleep(_REQUEUE_DELAY_S)
        await _hand_back(claim, reason="a database error")
        raise DeliveryLostError(idempotency_key) from exc


async def _prepare_claimed_command(
    cmd: DoStepCommand | DoCommitCommand | DoCompensationCommand,
    command_type: CommandType,
    *,
    claim: HeldClaim,
    handler_started_at: datetime,
    headers: dict[str, str],
) -> _WorkerCommandExecution | None:
    """Load what the step needs. None when that fails for good, which is then reported."""
    saga_trace_id = cmd.saga_trace_id
    step_span_id = cmd.step_span_id
    namespace = claim.namespace
    idempotency_key = claim.idempotency_key
    claim_token = claim.claim_token
    worker_name = str(cmd.worker_name)
    worker_version = str(cmd.worker_version)
    trace_context = {"headers": dict(headers)}
    timing_acc = WorkerTimingAccumulator()
    usage_acc = WorkerUsageAccumulator()

    timing_acc.start("worker_init")
    try:
        prepared = await _prepare_worker_command(
            cmd,
            namespace=namespace,
            saga_trace_id=saga_trace_id,
            step_span_id=step_span_id,
        )
    except ValueError as e:
        timing_acc.stop("worker_init", bucket="worker_init_ms")
        logger.error("Command prepare failed: %s", e)
        await _finalize_worker_config_load_failure(
            cmd=cmd,
            command_type=command_type,
            error=str(e),
            trace_context=trace_context,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
        )
        return None
    timing_acc.stop("worker_init", bucket="worker_init_ms")

    timing_acc.start("setup")
    try:
        assert_worker_snapshot_version(
            getattr(cmd, "worker_snapshot", None),
            expected_version=worker_version,
        )
        worker_definition, secret = await load_worker_config(worker_name, namespace, worker_version)
    except (ValueError, CatalogError) as e:
        timing_acc.stop("setup", bucket="setup_ms")
        logger.error("Worker config load failed: %s", e)
        await _finalize_worker_config_load_failure(
            cmd=cmd,
            command_type=command_type,
            error=str(e),
            trace_context=trace_context,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            error_code=(
                e.code if isinstance(e, CatalogError) else ErrorCode.WORKER_CONFIG_LOAD_FAILED
            ),
        )
        return None

    scope = _build_execution_scope(
        namespace=namespace,
        saga_trace_id=saga_trace_id,
        step_span_id=step_span_id,
        idempotency_key=idempotency_key,
        command_type=command_type,
        worker_name=worker_definition.name,
        worker_version=worker_definition.version,
        trace_context=trace_context,
    )

    injection_context: dict[str, Any] = {
        "claim": claim,
        "step_id": prepared.step_id,
        "timeout_seconds": prepared.timeout_seconds,
        "headers": headers,
        "execution_scope": scope,
        "worker_definition": worker_definition,
        "resource_specs": prepared.resource_specs,
        "skills_definition": prepared.skills_definition,
        "saga_vars": prepared.saga_vars,
        "timing": timing_acc,
        "usage": usage_acc,
    }

    try:
        # Commit and compensation steps call one tool; only reason steps run an agent.
        adapter = (
            resolve_adapter(
                worker_definition=worker_definition,
                secret=secret,
                context=injection_context,
            )
            if isinstance(cmd, DoStepCommand)
            else None
        )
    except Exception as e:
        timing_acc.stop("setup", bucket="setup_ms")
        logger.exception("Worker adapter resolution failed: %s", e)
        await _finalize_adapter_resolution_failure(
            scope=scope,
            worker_definition=worker_definition,
            idempotency_key=idempotency_key,
            claim_token=claim_token,
            handler_started_at=handler_started_at,
            namespace=namespace,
            saga_trace_id=saga_trace_id,
            step_span_id=step_span_id,
            error=str(e),
        )
        return None
    timing_acc.stop("setup", bucket="setup_ms")

    await _record_definition_snapshot(
        scope=scope,
        worker_definition=worker_definition,
        tool_names_requested=_tool_names_from_specs(prepared.tool_specs),
    )

    logger.info(
        "Worker processing command (%s) for Step %s (Trace: %s)",
        _command_type_wire(command_type),
        step_span_id,
        saga_trace_id,
    )

    async with in_transaction() as conn:
        await get_registry().worker.on_execution_started(
            scope=scope,
            conn=conn,
            worker_definition=worker_definition,
        )

    return _WorkerCommandExecution(
        cmd=cmd,
        command_type=command_type,
        adapter=adapter,
        prepared=prepared,
        worker_definition=worker_definition,
        injection_context=injection_context,
        scope=scope,
        idempotency_key=idempotency_key,
        claim_token=claim_token,
        claim=claim,
        handler_started_at=handler_started_at,
        namespace=namespace,
        saga_trace_id=saga_trace_id,
        step_span_id=step_span_id,
        timing_acc=timing_acc,
        usage_acc=usage_acc,
    )


async def _dispatch_worker_command_execution(execution: _WorkerCommandExecution) -> None:
    cmd = execution.cmd
    if isinstance(cmd, DoCompensationCommand):
        await _run_compensation_command(
            run=lambda: execution.run_guarded(
                lambda: run_compensation_step(
                    worker_definition=execution.worker_definition,
                    arguments=cmd.original_input,
                    tool_specs=execution.prepared.tool_specs,
                    idempotency_key=cmd.idempotency_key,
                    context=execution.injection_context,
                )
            ),
            scope=execution.scope,
            worker_definition=execution.worker_definition,
            idempotency_key=execution.idempotency_key,
            claim_token=execution.claim_token,
            handler_started_at=execution.handler_started_at,
            namespace=execution.namespace,
            saga_trace_id=execution.saga_trace_id,
            step_span_id=execution.step_span_id,
            timing_acc=execution.timing_acc,
            usage_acc=execution.usage_acc,
        )
        return

    if isinstance(cmd, DoStepCommand):
        prompt_template = execution.prepared.prompt_template
        if not prompt_template:
            raise ValueError("DO_STEP prepare did not load prompt_template")
        await _run_forward_command(
            run=lambda: execution.run_guarded(
                lambda: execution.adapter.run_step(
                    system_prompt=execution.worker_definition.system_prompt,
                    prompt_template=prompt_template,
                    arguments=cmd.arguments,
                    tool_specs=execution.prepared.tool_specs,
                    resource_specs=execution.prepared.resource_specs,
                    skill_specs=execution.prepared.skill_specs,
                    context=execution.injection_context,
                    output_schema=execution.prepared.output_schema,
                    max_turns=execution.prepared.max_turns,
                    max_step_tokens=effective_max_step_tokens(execution.prepared.max_step_tokens),
                    max_completion_tokens=effective_max_completion_tokens(
                        execution.prepared.max_completion_tokens
                    ),
                    facts_extractors=execution.prepared.facts_extractors or None,
                    agent_adapter=execution.prepared.agent_adapter,  # type: ignore[arg-type]
                    tool_bind_keys=execution.prepared.tool_bind_keys or None,
                )
            ),
            scope=execution.scope,
            worker_definition=execution.worker_definition,
            idempotency_key=execution.idempotency_key,
            claim_token=execution.claim_token,
            handler_started_at=execution.handler_started_at,
            namespace=execution.namespace,
            saga_trace_id=execution.saga_trace_id,
            step_span_id=execution.step_span_id,
            failure_log_prefix="Step",
            generic_error_code=ErrorCode.STEP_FAILED,
            success_log_message="Reported STEP_COMPLETED for step %s",
            timing_acc=execution.timing_acc,
            usage_acc=execution.usage_acc,
        )
        return

    if isinstance(cmd, DoCommitCommand):
        await _run_forward_command(
            run=lambda: execution.run_guarded(
                lambda: run_commit_step(
                    worker_definition=execution.worker_definition,
                    arguments=cmd.arguments,
                    tool_specs=execution.prepared.tool_specs,
                    context=execution.injection_context,
                    output_schema=execution.prepared.output_schema,
                )
            ),
            scope=execution.scope,
            worker_definition=execution.worker_definition,
            idempotency_key=execution.idempotency_key,
            claim_token=execution.claim_token,
            handler_started_at=execution.handler_started_at,
            namespace=execution.namespace,
            saga_trace_id=execution.saga_trace_id,
            step_span_id=execution.step_span_id,
            failure_log_prefix="Commit step",
            generic_error_code=ErrorCode.COMMIT_FAILED,
            success_log_message="Reported STEP_COMPLETED for commit step %s",
            timing_acc=execution.timing_acc,
            usage_acc=execution.usage_acc,
        )


# Write a real step_name. Not boilerplate.
@trace_boundary(span_name_key="step_name")
async def handle_worker_command(raw_command: dict[str, Any]) -> None:
    """Main entry point for worker commands: parse, load config, run adapter, report result.

    Dispatches on type (DO_STEP, DO_COMMIT, EXECUTE_COMPENSATION). Invalid commands are
    logged and dropped (no exception). Reports outcomes via outbox
    (STEP_COMPLETED, STEP_FAILED, STEP_COMPENSATED, etc.).

    Args:
        raw_command: Command dict with type, saga_trace_id, step_span_id,
            namespace, worker_name, idempotency_key, and type-specific fields.
    """
    execution = await _prepare_worker_command_execution(raw_command)
    if execution is None:
        return
    try:
        await _dispatch_worker_command_execution(execution)
    except asyncio.CancelledError:
        await _hand_back(execution.claim, reason="shutdown")
        raise
    except StepClosedError:
        await _finish_closed_step(execution)


async def _finish_closed_step(execution: _WorkerCommandExecution) -> None:
    """Finish the command without a result, so that it is not delivered again."""
    logger.warning(
        "Step %s was closed while it ran; its next tool call was not sent",
        execution.step_span_id,
    )

    async def _write(conn: BaseDBAsyncClient) -> None:
        await mark_claim_result_emitted(
            idempotency_key=execution.idempotency_key,
            claim_token=execution.claim_token,
            handler_started_at=execution.handler_started_at,
            conn=conn,
        )

    await _save(_write)


async def _hand_back(claim: HeldClaim, *, reason: str) -> None:
    """Let another worker start a command that this one cannot finish.

    Raises:
        DeliveryReleasedError: The claim is released. Otherwise the result was already
            reported, or the claim is left for the reaper.
    """
    try:
        released = await claim.release()
    except Exception:
        logger.exception("Could not release claim %s; it will be reaped", claim.idempotency_key)
        return
    if released:
        logger.warning("Command %s interrupted by %s, handed back", claim.idempotency_key, reason)
        raise DeliveryReleasedError(claim.idempotency_key)


def _env_var_for_provider(provider: str) -> str | None:
    """Return the environment variable name for the provider's API key, or None if no fallback."""
    normalized = (provider or "").strip().lower()
    if normalized in ("openai", "local"):
        return "OPENAI_API_KEY"
    if normalized == "anthropic":
        return "ANTHROPIC_API_KEY"
    if normalized == "azure":
        return "AZURE_OPENAI_API_KEY"
    return None


def _strip_non_empty(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _api_key_from_secret(secret: ProviderSecret | None) -> str | None:
    if secret is None:
        return None
    return _strip_non_empty(secret.api_key)


def _api_key_from_env(provider: str) -> str | None:
    env_var = _env_var_for_provider(provider)
    if not env_var:
        logger.debug("No env fallback for provider %r.", provider)
        return None
    raw = os.environ.get(env_var)
    present = env_var in os.environ
    logger.info(
        "Env fallback for %s: %s present=%s, non_empty=%s",
        provider,
        env_var,
        present,
        bool(_strip_non_empty(raw)),
    )
    api_key = _strip_non_empty(raw)
    if api_key:
        logger.info("Provider %s authenticated via environment fallback.", provider)
    return api_key


def _raise_missing_api_key(*, provider: str, namespace: str) -> None:
    logger.error(
        "Provider %s auth missing in namespace %s.",
        provider,
        namespace,
    )
    raise ValueError(
        f"No API key found for {provider} (Namespace: {namespace}). "
        "Add a row to provider_secrets or set the provider's API key in the environment."
    )


_COMMAND_PARSERS: dict[
    CommandType,
    type[DoStepCommand] | type[DoCommitCommand] | type[DoCompensationCommand],
] = {
    CommandType.DO_STEP: DoStepCommand,
    CommandType.DO_COMMIT: DoCommitCommand,
    CommandType.EXECUTE_COMPENSATION: DoCompensationCommand,
}


def _coerce_command_type(raw: Any) -> CommandType | None:
    if isinstance(raw, CommandType):
        return raw
    if isinstance(raw, str):
        try:
            return CommandType(raw)
        except ValueError:
            return None
    return None


async def _reject_worker_command(
    *,
    raw_command: dict[str, Any],
    reason: str,
    rejection_code: str,
    detail: str | None = None,
) -> None:
    await get_registry().worker.on_command_rejected(
        scope=None,
        reason=reason[:512],
        raw_command=raw_command,
        rejection_code=rejection_code,
        detail=(detail or reason)[:512],
    )


async def _parse_worker_command(
    raw_command: dict[str, Any],
) -> tuple[DoStepCommand | DoCommitCommand | DoCompensationCommand, CommandType] | None:
    try:
        wire = coerce_worker_command_dict(raw_command)
        command_type = _coerce_command_type(wire.get("type"))
        if command_type is None:
            logger.error("Unknown command type: %s", wire.get("type"))
            await _reject_worker_command(
                raw_command=raw_command,
                reason=f"unknown command type: {wire.get('type')!r}",
                rejection_code="unknown_command_type",
            )
            return None
        parser = _COMMAND_PARSERS[command_type]
        return parser(**wire), command_type
    except ValidationError as e:
        logger.error("Dropping invalid command (schema mismatch): %s", e)
        detail = _validation_rejection_detail(e)
        await _reject_worker_command(
            raw_command=raw_command,
            reason=detail,
            rejection_code="schema_validation_failed",
            detail=detail,
        )
        return None


async def load_worker_config(
    worker_name: str, namespace: str, worker_version: str
) -> tuple[WorkerBlueprint, ProviderSecret | SimpleNamespace]:
    """Fetch WorkerBlueprint and API key for the given worker identity.

    Resolves the API key from (1) ProviderSecret in the DB, or (2) the provider's
    environment variable (e.g. OPENAI_API_KEY) when no secret exists or api_key
    is empty. `provider: local` does not require a key — an empty value is passed
    through and the LLM factory supplies a placeholder for OpenAI-compatible servers.

    Args:
        worker_name: Worker definition name.
        namespace: Tenant namespace.
        worker_version: Worker definition version.

    Returns:
        Tuple of (WorkerBlueprint, object with .api_key). The second element is
        either a ProviderSecret (from DB) or a SimpleNamespace(api_key=...) from env.

    Raises:
        CatalogDefinitionNotFoundError: When no matching worker row exists.
        InactiveCatalogDefinitionError: When the worker pin is soft-disabled.
        ValueError: If body is invalid or no API key.
    """
    row = await require_worker_definition(
        namespace=namespace,
        name=worker_name,
        version=worker_version,
    )
    try:
        worker_definition = parse_worker_blueprint(row.body)
    except ValidationError as exc:
        label = f"{worker_name}@{worker_version}"
        raise ValueError(f"WorkerDefinition {label} body is invalid: {exc}") from exc
    return worker_definition, await _resolve_provider_secret(
        namespace=namespace,
        worker_definition=worker_definition,
    )


async def _resolve_provider_secret(
    *,
    namespace: str,
    worker_definition: WorkerBlueprint,
) -> ProviderSecret | SimpleNamespace:
    if worker_definition.agent is not None:
        return SimpleNamespace(api_key="")
    provider = (worker_definition.provider or "").strip().lower()
    secret = await ProviderSecret.get_or_none(
        namespace=namespace, provider=worker_definition.provider
    )
    api_key = _api_key_from_secret(secret) or _api_key_from_env(provider)
    if not api_key and provider not in ("local", "mock"):
        _raise_missing_api_key(provider=provider, namespace=namespace)

    if secret is not None and _api_key_from_secret(secret):
        return secret
    return SimpleNamespace(api_key=api_key or "")


async def report_result(
    namespace: str,
    trace_id: str,
    span_id: str,
    event_type: EventType,
    output: dict[str, Any],
    conn: BaseDBAsyncClient | None = None,
    error_code: ErrorCode = ErrorCode.STEP_FAILED,
    timing: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
) -> None:
    """Emit step result to engine via outbox (STEP_COMPENSATED, STEP_FAILED, COMPENSATION_FAILED).

    Args:
        namespace: Tenant namespace.
        trace_id: Saga trace_id.
        span_id: Step span_id.
        event_type: One of STEP_COMPENSATED, STEP_FAILED, COMPENSATION_FAILED.
        output: Result payload (and error_details for failure events).
        error_code: Why it failed (failure events only).
        conn: Optional DB connection for transactional emit (same transaction as ProcessedCommand).
        timing: Optional worker timing wire payload.
        usage: Optional worker LLM usage wire payload.
    """
    if event_type == EventType.STEP_COMPENSATED:
        event = StepCompensatedEvent(
            namespace=namespace,
            saga_trace_id=trace_id,
            step_span_id=span_id,
            type=EventType.STEP_COMPENSATED,
            output=output,
            timing=timing,
            usage=usage,
        )
    elif event_type == EventType.STEP_FAILED:
        event = StepFailedResultEvent(
            namespace=namespace,
            saga_trace_id=trace_id,
            step_span_id=span_id,
            output=output,
            error_code=error_code,
            error_details=output,
            timing=timing,
            usage=usage,
        )
    elif event_type == EventType.COMPENSATION_FAILED:
        event = CompensationFailedEvent(
            namespace=namespace,
            saga_trace_id=trace_id,
            step_span_id=span_id,
            output=output,
            error_code=error_code,
            error_details=output,
            timing=timing,
            usage=usage,
        )
    else:
        logger.error("Unknown event_type %s for report_result; dropping.", event_type)
        return

    await emit_saga_event(
        topic=TOPIC_ORCHESTRATOR_EVENTS,
        event_type=event_type.value,
        payload_schema=event,
        conn=conn,
    )
    logger.info("Reported %s to engine for step %s", event_type.value, span_id)
