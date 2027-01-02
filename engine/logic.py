import hashlib
import logging
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from common.catalog_artifacts import (
    load_output_schema_for_step,
    load_policy_definition,
    load_policy_definition_for_step,
    load_prompt_template,
    load_skills_definitions,
)
from common.command_specs import slim_tool_specs
from common.compensation import (
    compensation_candidate_q,
    compensation_tool_resource_specs,
    forward_needs_undo,
    undo_catalog_pin,
    undo_max_turns,
    undo_spec_from_forward,
    undo_timeout_seconds,
)
from common.compensation_context import (
    compensation_parameter_context,
    failure_summary,
    step_output_for_saga_context,
    worker_snapshot_for_compensation,
)
from common.contracts import (
    CommandType,
    CompensationFailedIngestEvent,
    DoCommitCommand,
    DoCompensationCommand,
    DoStepCommand,
    HumanApprovedIngestEvent,
    HumanRejectedIngestEvent,
    HumanRetryIngestEvent,
    SagaEventPayload,
    SagaIngestEvent,
    SagaStartedEvent,
    StepCompensatedIngestEvent,
    StepCompletedIngestEvent,
    StepFailedEvent,
    coerce_saga_ingest_dict,
)
from common.error_codes import ErrorCode
from common.exceptions import UnrecoverableError
from common.execution_timing import EngineTimingAccumulator, elapsed_ms, merge_pending_engine
from common.hitl_retry import (
    HitlRetryLimitError,
    assert_hitl_retry_allowed,
    merge_hitl_retry_into_arguments,
)
from common.models import (
    EventType,
    OutboxEvent,
    ProcessedIngestEvent,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.outbox import emit_saga_event
from common.plugins.registry import get_registry
from common.policy_gate import (
    PolicyGateOutcome,
    run_policy_gate,
    step_has_policy_gate,
)
from common.schemas.engine_events import AuditEngineEventType
from common.schemas.saga import WORKER_STEP_KINDS, is_engine_native_kind
from common.skills import skills_coverage_gaps, skills_definition_by_name
from common.step_input_schema import (
    assert_jsonpath_bindings_resolved,
    validate_resolved_arguments_against_input_ports,
)
from common.step_output import (
    step_context_entry_for_saga,
    validate_business_data_schema,
)
from common.step_when import (
    PolicyEvaluationError,
    evaluate_step_when,
    step_when_binding,
)
from common.telemetry import trace_boundary, trace_step
from common.topics import TOPIC_ORCHESTRATOR_EVENTS, TOPIC_WORKER_COMMANDS
from common.utils import coerce_dict, hash_canonical_dict, status_value
from common.worker_ref import resolve_worker_from_compensation
from opentelemetry import trace
from pydantic import TypeAdapter, ValidationError
from tortoise.backends.base.client import BaseDBAsyncClient
from tortoise.exceptions import DoesNotExist
from tortoise.expressions import F, RawSQL, Subquery
from tortoise.functions import Coalesce, Min, Trim
from tortoise.transactions import in_transaction

from engine.execution_timing import (
    add_engine_bucket_ms,
    apply_pending_engine_timing,
    apply_schedule_engine_timing_on_policy_denial,
    clear_step_timing_fields,
    finalize_step_execution_timing,
    merge_step_timing_if_needed,
)
from engine.execution_usage import (
    finalize_step_execution_usage,
    merge_step_usage_if_needed,
)
from engine.saga_rows import lock_saga, set_saga_step_entry
from engine.step_writes import flush_staged, save_fields, save_many, stage_fields
from engine.undo_rows import UNDO_NEEDS_APPROVAL, UNDO_VALUES_MISSING
from engine.utils import resolve_parameters_spec, resolve_undo_arguments

if TYPE_CHECKING:
    from common.resource_specs import ResourceSpec


_WHEN_SKIP_FIELDS = ("status", "end_time", "execution_timing")


class _WhenSkips:
    """Forward rows skipped by ``when.cel`` in one scheduling pass, written together.

    :meth:`add` marks a row ``SKIPPED`` in memory (and, for a loop-body step, stages its
    cleared ``context.steps`` entry on the saga). :meth:`flush` writes every pending row in
    one statement (``save_many``), then fires each row's ``on_step_transition`` in skip order,
    so each hook still runs after its row is persisted. Callers flush before anything that may
    read those rows or act on the saga: dispatch, failure, completion, loop control.
    """

    def __init__(
        self,
        saga: SagaInstance,
        *,
        db_conn: BaseDBAsyncClient,
        trace_context: dict[str, Any] | None,
    ) -> None:
        self.saga = saga
        self.db_conn = db_conn
        self.trace_context = trace_context
        self.count = 0
        self._pending: list[tuple[SagaStepInstance, str]] = []

    def add(self, step: SagaStepInstance, *, when_cel_ms: int) -> None:
        from_status = status_value(step.status)
        step.status = StepStatus.SKIPPED
        step.end_time = datetime.now(UTC)
        if when_cel_ms > 0:
            from common.execution_timing import merge_execution_timing

            step.execution_timing = merge_execution_timing(engine={"when_cel_ms": when_cel_ms})
        if step.loop_id:
            # Loop body reuse of step ids: clear latest-wins so until.cel cannot see a
            # prior iteration's output after this iteration skipped the step.
            set_saga_step_entry(
                self.saga,
                step.step_id,
                step_context_entry_for_saga(None),
                empty_context={"input": {}, "steps": {}, "loops": {}},
            )
        self._pending.append((step, from_status))
        self.count += 1

    async def flush(self) -> None:
        if not self._pending:
            return
        pending, self._pending = self._pending, []
        await save_many([step for step, _ in pending], conn=self.db_conn, fields=_WHEN_SKIP_FIELDS)
        for step, from_status in pending:
            await get_registry().engine.on_step_transition(
                saga=self.saga,
                step=step,
                from_status=from_status,
                to_status=status_value(StepStatus.SKIPPED),
                conn=self.db_conn,
                trace_context=self.trace_context,
                reason="when_false",
            )


async def _notify_when_skipped_summary(
    saga: SagaInstance,
    *,
    skipped_count: int,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
) -> None:
    if skipped_count <= 0:
        return
    logger.info(
        "Skipped %s step(s) of saga %s: when.cel is false",
        skipped_count,
        saga.trace_id,
        extra={"skipped_count": skipped_count},
    )
    await get_registry().engine.on_steps_skipped_summary(
        namespace=saga.namespace,
        saga_trace_id=saga.trace_id,
        skipped_count=skipped_count,
        conn=db_conn,
        trace_context=trace_context,
        saga=saga,
        reason="when_false",
    )


def _forward_rows(saga: SagaInstance, after_seq: int, db_conn: BaseDBAsyncClient):
    return (
        SagaStepInstance.filter(
            saga_trace_id=saga.trace_id,
            compensates_span_id__isnull=True,
            forward_seq__gt=after_seq,
        )
        .using_db(db_conn)
        .select_for_update()
        .order_by("forward_seq")
    )


async def _lock_next_forward_candidate(
    saga: SagaInstance,
    after_seq: int,
    *,
    db_conn: BaseDBAsyncClient,
) -> SagaStepInstance | None:
    """Lock the first forward row with ``forward_seq > after_seq`` (one row, index-ordered)."""
    return await _forward_rows(saga, after_seq, db_conn).first()


# Upper bound on rows fetched per query while walking a run of ``when.cel`` skips.
_FORWARD_RUN_LIMIT = 50


async def _lock_forward_run(
    saga: SagaInstance,
    after_seq: int,
    *,
    db_conn: BaseDBAsyncClient,
) -> list[SagaStepInstance]:
    """Lock forward rows after ``after_seq`` up to and including the next one without
    ``when.cel`` (all remaining rows when none is left), at most ``_FORWARD_RUN_LIMIT``.

    Past a skipped step the scheduler visits rows until one runs; a row without ``when.cel``
    always runs, so rows beyond it are never needed. A SQL-side "unconditional" row (NULL or
    blank after ``TRIM``) is also unconditional in Python (``str.strip`` trims more), so the
    bound never cuts a run short; a whitespace-only condition SQL does not trim only makes the
    run longer than needed.
    """
    next_unconditional = Subquery(
        SagaStepInstance.filter(
            saga_trace_id=saga.trace_id,
            compensates_span_id__isnull=True,
            forward_seq__gt=after_seq,
        )
        .using_db(db_conn)
        .annotate(when_trimmed=Coalesce(Trim("when_cel"), ""))
        .filter(when_trimmed="")
        .annotate(run_end=Min("forward_seq"))
        .values("run_end")
    )
    return (
        await _forward_rows(saga, after_seq, db_conn)
        .annotate(run_end=Coalesce(next_unconditional, 2**31 - 1))
        .filter(forward_seq__lte=F("run_end"))
        .limit(_FORWARD_RUN_LIMIT)
    )


async def _forward_candidates(
    saga: SagaInstance,
    after_seq: int,
    *,
    db_conn: BaseDBAsyncClient,
) -> AsyncGenerator[SagaStepInstance, None]:
    """Yield the forward rows after ``after_seq`` in order, each locked, fetched lazily.

    The first row is locked alone (the common case: it runs). Further rows are fetched only
    when the caller continues after a ``when.cel`` skip, in batches of up to
    ``_FORWARD_RUN_LIMIT`` via ``_lock_forward_run``.
    """
    step = await _lock_next_forward_candidate(saga, after_seq, db_conn=db_conn)
    if step is None:
        return
    yield step
    cursor = step.forward_seq
    while True:
        run = await _lock_forward_run(saga, cursor, db_conn=db_conn)
        for step in run:
            yield step
        if len(run) < _FORWARD_RUN_LIMIT:
            return
        cursor = run[-1].forward_seq


def _evaluate_when(
    saga: SagaInstance, step: SagaStepInstance, when_cel: str
) -> tuple[bool | PolicyEvaluationError, int]:
    """Return ``(should_run_or_error, when_cel_ms)``.

    ``should_run_or_error`` is a bool on success, or a ``PolicyEvaluationError`` when CEL fails.
    """
    when_start = time.perf_counter()
    try:
        should_run = evaluate_step_when(
            cel_source=when_cel,
            binding=step_when_binding(saga=saga, step=step),
        )
    except PolicyEvaluationError as e:
        return e, elapsed_ms(when_start)
    return should_run, elapsed_ms(when_start)


async def _fail_step_on_when_error(
    saga: SagaInstance,
    step: SagaStepInstance,
    error: PolicyEvaluationError,
    *,
    when_ms: int,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
) -> None:
    synthetic = StepFailedEvent(
        saga_trace_id=saga.trace_id,
        namespace=saga.namespace,
        event_type=EventType.STEP_FAILED.value,
        step_span_id=step.span_id,
        error_code=ErrorCode.WHEN_EVALUATION_FAILED,
        error_details={"message": str(error)},
    )
    if when_ms > 0:
        from common.execution_timing import merge_execution_timing

        step.execution_timing = merge_execution_timing(engine={"when_cel_ms": when_ms})
        # Written by the failure transition's single step UPDATE below.
        stage_fields(step, "execution_timing")
    await _apply_step_failure_lifecycle(
        saga,
        step,
        synthetic,
        db_conn,
        trace_context=trace_context,
    )


async def _handle_skipped_loop_step(
    saga: SagaInstance,
    step: SagaStepInstance,
    skips: _WhenSkips,
    *,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
) -> bool:
    """A skipped loop-body step may end its body (SKIPPED is clean completion); True when
    loop control took over scheduling. Pending skips are written first: loop control may
    schedule, complete or fail the saga."""
    from engine.loop_control import handle_possible_loop_boundary

    await skips.flush()
    handled = await handle_possible_loop_boundary(
        saga,
        step,
        db_conn=db_conn,
        trace_context=trace_context,
        schedule_next=_schedule_next_forward_step,
    )
    if handled:
        await _notify_when_skipped_summary(
            saga,
            skipped_count=skips.count,
            db_conn=db_conn,
            trace_context=trace_context,
        )
    return handled


async def _dispatch_scheduled_step(
    saga: SagaInstance,
    step: SagaStepInstance,
    *,
    when_ms: int | None,
    skipped_count: int,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
) -> None:
    schedule_acc = EngineTimingAccumulator()
    if when_ms is not None:
        schedule_acc.add_ms("when_cel_ms", when_ms)
    await _notify_when_skipped_summary(
        saga,
        skipped_count=skipped_count,
        db_conn=db_conn,
        trace_context=trace_context,
    )
    await trigger_step(
        saga,
        step.forward_seq,
        db_conn=db_conn,
        trace_context=trace_context,
        schedule_engine_add=schedule_acc.to_dict() if schedule_acc.to_dict() else None,
        locked_step=step,
    )


async def _schedule_next_forward_step(
    saga: SagaInstance,
    after_seq: int,
    *,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None = None,
) -> None:
    """Schedule the next eligible forward step by ``forward_seq`` ASC after ``after_seq``.

    Skips rows whose ``when.cel`` is false. When no remaining forward rows exist,
    completes the saga (delay-tail may still mint more rows via loop control before
    this path is used).

    Only the rows visited are read, each under ``FOR UPDATE``: the next row alone, and — only
    after a ``when.cel`` skip — the rest of that run in one query (``_forward_candidates``).
    Skipped rows are written together (``_WhenSkips``), not one UPDATE each. The dispatched row
    is handed to ``trigger_step`` already locked.
    """
    skips = _WhenSkips(saga, db_conn=db_conn, trace_context=trace_context)
    async with aclosing(_forward_candidates(saga, after_seq, db_conn=db_conn)) as candidates:
        async for step in candidates:
            when_cel = (step.when_cel or "").strip()
            when_ms: int | None = None
            if when_cel:
                outcome, when_ms = _evaluate_when(saga, step, when_cel)
                if isinstance(outcome, PolicyEvaluationError):
                    await skips.flush()
                    await _fail_step_on_when_error(
                        saga,
                        step,
                        outcome,
                        when_ms=when_ms,
                        db_conn=db_conn,
                        trace_context=trace_context,
                    )
                    return
                if not outcome:
                    skips.add(step, when_cel_ms=when_ms)
                    if step.loop_id and await _handle_skipped_loop_step(
                        saga, step, skips, db_conn=db_conn, trace_context=trace_context
                    ):
                        return
                    continue
            await skips.flush()
            await _dispatch_scheduled_step(
                saga,
                step,
                when_ms=when_ms,
                skipped_count=skips.count,
                db_conn=db_conn,
                trace_context=trace_context,
            )
            return

    await skips.flush()
    await _notify_when_skipped_summary(
        saga,
        skipped_count=skips.count,
        db_conn=db_conn,
        trace_context=trace_context,
    )
    await handle_saga_completion(saga, db_conn=db_conn, trace_context=trace_context)


async def _mark_unreachable_forward_steps_skipped(
    saga_trace_id: str, *, db_conn: BaseDBAsyncClient
) -> int:
    """Mark forward rows still ``PENDING`` as ``SKIPPED`` when the saga cannot run them.

    Avoids leaving later blueprint steps ``PENDING`` after saga ``FAILED`` at an early
    step, or ``COMPENSATED`` / ``COMPLETED`` without those steps ever starting.

    Returns:
        Number of rows updated.
    """
    ended = datetime.now(UTC)
    return await (
        SagaStepInstance.filter(
            saga_trace_id=saga_trace_id,
            compensates_span_id__isnull=True,
            status=StepStatus.PENDING,
        )
        .using_db(db_conn)
        .update(status=StepStatus.SKIPPED, end_time=ended)
    )


def _ingest_trace_context(event: SagaIngestEvent | StepFailedEvent) -> dict[str, Any]:
    trace_context = getattr(event, "trace_context", None)
    return dict(trace_context) if isinstance(trace_context, dict) else {}


def _ingest_event_type_wire(event: SagaIngestEvent) -> str:
    return str(event.event_type)


def _ingest_dedup_claim_sql(dialect: str) -> str:
    """``INSERT … ON CONFLICT DO NOTHING RETURNING`` for the ingest dedup log.

    Postgres (production) uses ``$n`` placeholders; SQLite (unit tests) uses ``?``. Both
    support ``ON CONFLICT … DO NOTHING`` and ``RETURNING``.
    """
    table = ProcessedIngestEvent._meta.db_table
    if dialect == "postgres":
        values = "$1, $2"
    elif dialect == "sqlite":
        values = "?, ?"
    else:
        raise NotImplementedError(f"ingest dedup claim not implemented for dialect {dialect!r}")
    return (
        f'INSERT INTO "{table}" ("event_dedup_key", "created_at") VALUES ({values}) '
        'ON CONFLICT ("event_dedup_key") DO NOTHING RETURNING "event_dedup_key"'
    )


def _ingest_dedup_key(event: SagaIngestEvent, event_data: dict[str, Any]) -> str:
    """``{trace}:{event_type}:{span}``; HUMAN_RETRY adds a digest of its request key.

    A step may be retried several times (``hitl_max_retries``), and every retry request has its
    own outbox idempotency key — but that key is stripped from the ingest payload, so without
    it each later retry of the same step would collide with the first one's dedup key and be
    silently dropped. A redelivery of the *same* retry request keeps the same key and is still
    deduplicated. Hashed so client-supplied retry tokens cannot overflow the 256-char column.
    """
    step_span_id = getattr(event, "step_span_id", None) or ""
    key = f"{event.saga_trace_id}:{event.event_type}:{step_span_id}"
    if event.event_type == EventType.HUMAN_RETRY:
        request_key = event_data.get("idempotency_key")
        if isinstance(request_key, str) and request_key:
            digest = hashlib.sha256(request_key.encode("utf-8")).hexdigest()[:32]
            key = f"{key}:{digest}"
    return key


async def _claim_ingest_dedup_key(event_dedup_key: str, *, conn: BaseDBAsyncClient) -> bool:
    """Record ``event_dedup_key`` in ``processed_ingest_events``; False if already present.

    Uses one conflict-tolerant INSERT. Duplicates surface as an empty ``RETURNING`` set, so
    the surrounding transaction stays usable (no aborted-txn ``IntegrityError`` path).

    If another transaction holds an uncommitted row for the same key, this statement waits,
    then either reports a duplicate (that txn committed) or claims the key (it rolled back).
    """
    rows = await conn.execute_query_dict(
        _ingest_dedup_claim_sql(conn.capabilities.dialect),
        [event_dedup_key, datetime.now(UTC)],
    )
    return bool(rows)


async def _notify_skipped_ingest(
    event: SagaIngestEvent,
    *,
    dedup_reason: str,
    conn: BaseDBAsyncClient,
    event_dedup_key: str | None = None,
) -> None:
    step_span_id = getattr(event, "step_span_id", None) or ""
    dedup_key = event_dedup_key or (
        f"{event.saga_trace_id}:{_ingest_event_type_wire(event)}:{step_span_id}"
    )
    await get_registry().engine.on_ingest_deduplicated(
        namespace=event.namespace,
        saga_trace_id=event.saga_trace_id,
        step_span_id=step_span_id,
        reason=dedup_reason,
        conn=conn,
        trace_context=_ingest_trace_context(event),
        ingest_event_type=_ingest_event_type_wire(event),
        event_dedup_key=dedup_key,
        dedup_reason=dedup_reason,
    )


async def _notify_unreachable_steps_skipped(
    saga: SagaInstance,
    *,
    reason: str,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None = None,
) -> int:
    skipped_count = await _mark_unreachable_forward_steps_skipped(saga.trace_id, db_conn=db_conn)
    if skipped_count > 0:
        await get_registry().engine.on_steps_skipped_summary(
            namespace=saga.namespace,
            saga_trace_id=saga.trace_id,
            skipped_count=skipped_count,
            conn=db_conn,
            trace_context=trace_context,
            saga=saga,
            reason=reason,
        )
    return skipped_count


logger = logging.getLogger(__name__)

# Step fields staged on the ingest path by timing/usage merges (``merge_step_timing_if_needed``,
# ``merge_step_usage_if_needed``, ``add_engine_bucket_ms``). Every partial step save that ends an
# ingest transition includes them so staged values are never dropped.
_STEP_TIMING_USAGE_FIELDS = ("execution_timing", "pending_engine_timing", "execution_usage")

# SagaIngestEvent is an Annotated Union; validate with TypeAdapter.
_saga_ingest_adapter = TypeAdapter(SagaIngestEvent)

POLICY_PHASE_AFTER_REASON = "after_reason"
POLICY_PHASE_BEFORE_COMMIT = "before_commit"


def _event_log_fields(event: SagaIngestEvent | StepFailedEvent) -> dict[str, Any]:
    """Structured log attributes for an ingest event (``extra=``). The saga trace id and the
    event's step span are already bound to every record by ``trace_boundary``."""
    return {
        "event_type": str(event.event_type),
        "step_span_id": getattr(event, "step_span_id", None),
    }


def _mark_ingest_skipped_span(*, dedup_reason: str) -> None:
    """Record dedup/skip on the active consumer span (``process_saga_event`` / ``trace_boundary``)."""
    span = trace.get_current_span()
    if span.is_recording():
        span.set_attribute("ingest.skipped", True)
        span.set_attribute("ingest.skip_reason", dedup_reason)


def _first_tool_name(tool_specs: list[dict[str, Any]] | None) -> str:
    if not tool_specs:
        return ""
    first = tool_specs[0]
    if not isinstance(first, dict):
        return ""
    name = first.get("name")
    return str(name) if name else ""


def _policy_binding(
    *,
    phase: str,
    saga: SagaInstance,
    step: SagaStepInstance,
    arguments: dict[str, Any] | None = None,
    output: dict[str, Any] | None = None,
    tool_specs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ctx = coerce_dict(saga.context)
    return {
        "phase": phase,
        "input": coerce_dict(ctx.get("input")),
        "arguments": arguments or {},
        "output": output or {},
        "saga": {
            "trace_id": saga.trace_id,
            "namespace": saga.namespace,
            "status": status_value(saga.status),
        },
        "step": {
            "id": step.step_id,
            "name": step.step_name,
            "kind": step.step_kind,
            "order_index": step.order_index,
            "forward_seq": step.forward_seq,
        },
        "worker": {"name": step.worker, "version": step.worker_version},
        "tool": {"name": _first_tool_name(tool_specs)},
    }


# Notifications the engine emits (to ``engine-events``) in the same transaction that moves a
# saga to a terminal status, so plugins / outbox readers can observe the outcome. When the
# engine consumes them back, the announced state is already committed: ingesting them is a no-op.
_TERMINAL_NOTIFICATIONS = frozenset(
    {EventType.SAGA_COMPLETED, EventType.SAGA_FAILED, EventType.SAGA_COMPENSATED}
)


class SagaCompletedRejectedError(UnrecoverableError):
    """A ``SAGA_COMPLETED`` event arrived for a saga that is not ``COMPLETED``.

    The engine emits ``SAGA_COMPLETED`` only in the transaction that completes the saga, and
    no saga ever leaves ``COMPLETED``; such an event therefore did not come from the engine
    and must not complete (or otherwise touch) the saga. Raised from ingest, so the consumer
    marks the outbox row ``FAILED`` and the error is recorded on the ingest span.
    """

    def __init__(self, *, saga_trace_id: str, namespace: str, status: str) -> None:
        self.saga_trace_id = saga_trace_id
        self.namespace = namespace
        self.status = status
        super().__init__(
            f"Rejected SAGA_COMPLETED for saga {saga_trace_id} (namespace {namespace!r}): "
            f"saga is {status}, not COMPLETED. Only the engine completes sagas."
        )


async def _ingest_terminal_notification(event: SagaIngestEvent) -> bool:
    """Handle a terminal notification without a transaction; False for any other event.

    Terminal notifications never change state, so they take no dedup row (kept forever), no
    saga row lock and no writes:

    * ``SAGA_FAILED`` / ``SAGA_COMPENSATED`` — nothing to do; skipped without a DB round trip.
    * ``SAGA_COMPLETED`` — one unlocked status read. ``COMPLETED``: the engine's own
      notification (the status was committed with it), skipped. Unknown saga: not found, as
      for any event. Any other status: rejected with :class:`SagaCompletedRejectedError`.

    Raises:
        UnrecoverableError: ``SAGA_COMPLETED`` for an unknown saga.
        SagaCompletedRejectedError: ``SAGA_COMPLETED`` for a saga that is not ``COMPLETED``.
    """
    if event.event_type not in _TERMINAL_NOTIFICATIONS:
        return False
    if event.event_type == EventType.SAGA_COMPLETED:
        status = (
            await SagaInstance.filter(trace_id=event.saga_trace_id, namespace=event.namespace)
            .first()
            .values_list("status", flat=True)
        )
        if status is None:
            raise UnrecoverableError(
                f"Saga {event.saga_trace_id} not found for tenant {event.namespace}"
            )
        if status_value(status) != SagaStatus.COMPLETED.value:
            logger.error(
                "Rejected SAGA_COMPLETED for saga %s: status is %s, not COMPLETED; "
                "saga left unchanged.",
                event.saga_trace_id,
                status_value(status),
            )
            raise SagaCompletedRejectedError(
                saga_trace_id=event.saga_trace_id,
                namespace=event.namespace,
                status=status_value(status),
            )
    logger.debug(
        "Terminal notification %s for saga %s: already applied; nothing to ingest",
        event.event_type,
        event.saga_trace_id,
    )
    _mark_ingest_skipped_span(dedup_reason="terminal_notification")
    return True


@trace_boundary(span_name_key="event_type")
async def process_saga_event(event_data: dict) -> None:
    """Core saga orchestration: validate event, run state machine in a transaction.

    Flow: SAGA_STARTED → DO_STEP or DO_COMMIT per step → STEP_COMPLETED → next
    worker command or SAGA_COMPLETED. Commit steps may run policy ``cel`` on resolved
    ``arguments`` before ``DO_COMMIT`` is queued. STEP_FAILED triggers compensation.

    Args:
        event_data: Ingest event dict (event_type, saga_trace_id, namespace,
            step_span_id for step-level events, trace_context, etc.).

    Terminal notifications (SAGA_COMPLETED / SAGA_FAILED / SAGA_COMPENSATED) never change
    state and are handled before the transaction: see ``_ingest_terminal_notification``.

    Raises:
        ValidationError: If event_data does not match SagaIngestEvent union.
        UnrecoverableError: If saga not found for trace_id/namespace.
        SagaCompletedRejectedError: SAGA_COMPLETED for a saga that is not COMPLETED.
    """
    try:
        event = _saga_ingest_adapter.validate_python(coerce_saga_ingest_dict(event_data))
    except ValidationError:
        # Not logged here: the consumer logs the handler failure (with traceback) and the
        # ingest span records the exception.
        raise

    if await _ingest_terminal_notification(event):
        return

    async with in_transaction() as conn:
        try:
            event_dedup_key = _ingest_dedup_key(event, event_data)
            if not await _claim_ingest_dedup_key(event_dedup_key, conn=conn):
                logger.debug(
                    "Skipping already-processed %s (dedup key %s)",
                    event.event_type,
                    event_dedup_key,
                    extra=_event_log_fields(event),
                )
                await _notify_skipped_ingest(
                    event,
                    dedup_reason="processed_ingest_claim",
                    conn=conn,
                    event_dedup_key=event_dedup_key,
                )
                _mark_ingest_skipped_span(dedup_reason="processed_ingest_claim")
                return

            logger.info("Ingesting %s", event.event_type, extra=_event_log_fields(event))
            if logger.isEnabledFor(logging.DEBUG):
                # Full payload (step output, tool arguments): DEBUG only, and serialized
                # only when DEBUG is enabled.
                logger.debug("%s payload: %s", event.event_type, event.model_dump_json())

            # Lock only the saga row, without its blueprint columns (``engine.saga_rows``).
            # Handlers load the specific step rows they need (under FOR UPDATE); do not
            # prefetch ``saga.steps`` — that read every forward row with all heavy columns on
            # every event (O(steps) per event, unused).
            saga = await lock_saga(event.saga_trace_id, namespace=event.namespace, conn=conn)

            if not saga:
                raise UnrecoverableError(
                    f"Saga {event.saga_trace_id} not found for tenant {event.namespace}"
                )

            match event.event_type:
                case EventType.SAGA_STARTED:
                    await handle_saga_started(saga, event, db_conn=conn)
                case EventType.STEP_COMPLETED:
                    await handle_step_completed(saga, event, db_conn=conn)
                case EventType.HUMAN_APPROVED:
                    await handle_hitl_approved(saga, event, db_conn=conn)
                case EventType.HUMAN_REJECTED:
                    await handle_human_rejected(saga, event, db_conn=conn)
                case EventType.HUMAN_RETRY:
                    await handle_human_retry(saga, event, db_conn=conn)
                case EventType.STEP_FAILED:
                    await handle_step_failed(saga, event, db_conn=conn)
                case EventType.STEP_COMPENSATED:
                    await handle_compensation_completed(saga, event, db_conn=conn)
                case EventType.COMPENSATION_FAILED:
                    await handle_compensation_failed(saga, event, db_conn=conn)
                case EventType.SAGA_COMPLETED | EventType.SAGA_COMPENSATED | EventType.SAGA_FAILED:
                    # Not reached: terminal notifications are handled before the transaction
                    # and never change state (an ingested SAGA_COMPLETED must not complete a
                    # saga — only the engine's own scheduling does).
                    pass
                case _:
                    logger.warning("Unknown event_type: %s", event.event_type)
            # Handlers flush what they stage; this guarantees nothing staged on the event's
            # saga row is dropped at commit (no-op in the normal case).
            await flush_staged(saga, conn=conn)

        except DoesNotExist:
            # Logged by the consumer with the handler failure; not logged twice here.
            raise UnrecoverableError(f"Saga {event.saga_trace_id} not found.") from None


# --- HITL lifecycle helpers
async def _enter_hitl_hold(
    saga: SagaInstance,
    step: SagaStepInstance,
    *,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
    review_subject: Literal["output", "arguments"],
    pending_payload: dict[str, Any],
) -> None:
    """Pause forward execution for human review; emit FSM and HITL hooks."""
    step_from = status_value(step.status)
    saga_from = status_value(saga.status)
    await get_registry().engine.on_hitl_review_requested(
        saga=saga,
        step=step,
        conn=db_conn,
        trace_context=trace_context,
        review_subject=review_subject,
        pending_payload=pending_payload,
    )
    step.status = StepStatus.AWAITING_HUMAN
    step.pending_review_payload = pending_payload
    step.hitl_review_started_at = datetime.now(UTC)
    await save_fields(
        step,
        conn=db_conn,
        fields=[
            "status",
            "pending_review_payload",
            "hitl_review_started_at",
            *_STEP_TIMING_USAGE_FIELDS,
        ],
    )
    saga.status = SagaStatus.AWAITING_HUMAN
    await save_fields(saga, conn=db_conn, fields=["status"])
    await get_registry().engine.on_step_transition(
        saga=saga,
        step=step,
        from_status=step_from,
        to_status=status_value(StepStatus.AWAITING_HUMAN),
        conn=db_conn,
        trace_context=trace_context,
        event_type=AuditEngineEventType.STEP_AWAITING_HUMAN,
        reason="hitl_review_requested",
    )
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=saga_from,
        to_status=status_value(SagaStatus.AWAITING_HUMAN),
        conn=db_conn,
        trace_context=trace_context,
        event_type=AuditEngineEventType.SAGA_AWAITING_HUMAN,
        reason="hitl_review_requested",
    )


async def _resume_saga_running_from_hitl(
    saga: SagaInstance,
    *,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
    reason: str,
    persist: bool = True,
) -> None:
    """Move saga from AWAITING_HUMAN to RUNNING with an explicit audit transition.

    ``persist=False`` stages the ``status`` change for the caller's next saga write (or final
    ``flush_staged``), so a resume plus another saga transition in the same event share one
    UPDATE.
    """
    if saga.status != SagaStatus.AWAITING_HUMAN:
        return
    saga_from = status_value(saga.status)
    saga.status = SagaStatus.RUNNING
    if persist:
        await save_fields(saga, conn=db_conn, fields=["status"])
    else:
        stage_fields(saga, "status")
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=saga_from,
        to_status=status_value(SagaStatus.RUNNING),
        conn=db_conn,
        trace_context=trace_context,
        event_type=AuditEngineEventType.SAGA_RESUMED_FROM_HITL,
        reason=reason,
    )


def _rotate_step_idempotency_key_for_retry(step: SagaStepInstance, saga_trace_id: str) -> str:
    prior = step.idempotency_key
    step.idempotency_key = f"{saga_trace_id}-{step.step_id}-retry-{uuid.uuid4().hex[:8]}"
    return prior


async def _reset_step_for_worker_retry(
    saga: SagaInstance,
    step: SagaStepInstance,
    saga_trace_id: str,
    *,
    db_conn: BaseDBAsyncClient,
) -> str:
    """Clear draft step state, rotate idempotency key, drop ingest dedup. Returns prior key.

    The step reset is *staged*, not saved: the caller must hand this same ``step`` instance to
    ``trigger_step(locked_step=step)``, which writes it together with the dispatch fields in
    one UPDATE. The saga ``context`` is saved here (only when the step had an entry).
    """
    prior_key = step.idempotency_key
    _rotate_step_idempotency_key_for_retry(step, saga_trace_id)
    step.pending_review_payload = None
    step.output_payload = None
    step.error_code = None
    step.error_details = None
    step.end_time = None
    clear_step_timing_fields(step)
    stage_fields(
        step,
        "idempotency_key",
        "pending_review_payload",
        "output_payload",
        "error_code",
        "error_details",
        "end_time",
        *_STEP_TIMING_USAGE_FIELDS,
    )
    context = dict(saga.context) if saga.context else {"input": {}, "steps": {}}
    steps_map = context.get("steps")
    if isinstance(steps_map, dict) and step.step_id in steps_map:
        steps_map = dict(steps_map)
        del steps_map[step.step_id]
        context["steps"] = steps_map
        saga.context = context
        await save_fields(saga, conn=db_conn, fields=["context"])
    await _clear_worker_result_ingest_dedup(
        saga_trace_id,
        step.span_id,
        namespace=saga.namespace,
        db_conn=db_conn,
    )
    return prior_key


def _reset_step_for_hitl_retry(step: SagaStepInstance, saga_trace_id: str) -> str:
    """Clear held-step draft state and rotate worker idempotency key. Returns prior key.

    Staged, not saved: ``handle_human_retry`` passes this instance to
    ``trigger_step(locked_step=step)``, which writes it with the dispatch in one UPDATE.
    """
    prior_key = step.idempotency_key
    _rotate_step_idempotency_key_for_retry(step, saga_trace_id)
    step.pending_review_payload = None
    step.output_payload = None
    step.error_code = None
    step.error_details = None
    step.end_time = None
    step.hitl_review_started_at = None
    clear_step_timing_fields(step)
    stage_fields(
        step,
        "idempotency_key",
        "pending_review_payload",
        "output_payload",
        "error_code",
        "error_details",
        "end_time",
        "hitl_review_started_at",
        *_STEP_TIMING_USAGE_FIELDS,
    )
    return prior_key


async def _clear_worker_result_ingest_dedup(
    saga_trace_id: str,
    step_span_id: str,
    *,
    namespace: str,
    db_conn: BaseDBAsyncClient,
) -> None:
    """Drop prior worker-result ingest and outbox dedup so a retry can emit/ingest again.

    Orchestrator result events use a stable ``{trace}:{event_type}:{span}`` outbox
    idempotency key. Leaving the prior OutboxEvent row in place makes the worker's
    re-emit a unique-constraint no-op (and on Postgres aborts the claim-release
    transaction), so the engine never sees the retry outcome.
    """
    keys = [
        f"{saga_trace_id}:{EventType.STEP_COMPLETED.value}:{step_span_id}",
        f"{saga_trace_id}:{EventType.STEP_FAILED.value}:{step_span_id}",
    ]
    await ProcessedIngestEvent.filter(event_dedup_key__in=keys).using_db(db_conn).delete()
    await (
        OutboxEvent.filter(
            namespace=namespace,
            destination_topic=TOPIC_ORCHESTRATOR_EVENTS,
            idempotency_key__in=keys,
        )
        .using_db(db_conn)
        .delete()
    )


# --- STATE HANDLERS
@trace_step()
async def handle_saga_started(
    saga: SagaInstance, event: SagaStartedEvent, db_conn: BaseDBAsyncClient
) -> None:
    """On SAGA_STARTED: set saga RUNNING and trigger first step.

    Idempotent if saga is already RUNNING (duplicate event ignored).
    """
    if not saga:
        logger.error("Missing saga instance.")
        return

    if saga.status != SagaStatus.PENDING:
        logger.info(
            "Ignored duplicate SAGA_STARTED for saga %s (status %s)",
            saga.trace_id,
            status_value(saga.status),
        )
        return

    saga.status = SagaStatus.RUNNING
    # Staged: if the first step is held / fails / the saga completes while scheduling, that
    # saga write carries RUNNING along; otherwise the flush below writes it. One UPDATE.
    stage_fields(saga, "status")
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=status_value(SagaStatus.PENDING),
        to_status=status_value(SagaStatus.RUNNING),
        conn=db_conn,
        trace_context=_ingest_trace_context(event),
        event_type=AuditEngineEventType.SAGA_STARTED,
    )

    await _schedule_next_forward_step(
        saga,
        after_seq=-1,
        db_conn=db_conn,
        trace_context=_ingest_trace_context(event),
    )
    await flush_staged(saga, conn=db_conn)


@trace_step()
async def _finalize_step_output_and_advance(
    saga: SagaInstance,
    step: SagaStepInstance,
    output: dict[str, Any],
    db_conn: BaseDBAsyncClient,
    *,
    trace_context: dict[str, Any] | None = None,
) -> None:
    """Mark step COMPLETED, merge output into saga context, trigger next step or saga completion."""
    normalized = step_output_for_saga_context(output)
    from_status = status_value(step.status)
    step.status = StepStatus.COMPLETED
    step.output_payload = normalized
    step.pending_review_payload = None
    step.end_time = datetime.now(UTC)
    await save_fields(
        step,
        conn=db_conn,
        fields=[
            "status",
            "output_payload",
            "pending_review_payload",
            "end_time",
            *_STEP_TIMING_USAGE_FIELDS,
        ],
    )
    await get_registry().engine.on_step_transition(
        saga=saga,
        step=step,
        from_status=from_status,
        to_status=status_value(StepStatus.COMPLETED),
        conn=db_conn,
        trace_context=trace_context,
        event_type=AuditEngineEventType.STEP_COMPLETED,
        output_hash=hash_canonical_dict(normalized),
    )

    # Only this step's entry is written (key-level), not the whole context.
    set_saga_step_entry(
        saga,
        step.step_id,
        step_context_entry_for_saga(output),
        empty_context={"input": {}, "steps": {}},
    )
    await _resume_saga_running_from_hitl(
        saga,
        db_conn=db_conn,
        trace_context=trace_context,
        reason="step_completed_after_hitl",
        persist=False,
    )
    # Staged: the next saga write in this transition (HITL hold of the next step, saga
    # completion, failure) carries status + the context entry; otherwise the flush below
    # writes them. Terminal saga writes go through save_fields *before*
    # on_child_saga_terminal, so a parent join reading this saga's context sees it.
    stage_fields(saga, "status")

    from engine.loop_control import handle_possible_loop_boundary

    handled = await handle_possible_loop_boundary(
        saga,
        step,
        db_conn=db_conn,
        trace_context=trace_context,
        schedule_next=_schedule_next_forward_step,
    )
    if not handled:
        await _schedule_next_forward_step(
            saga,
            after_seq=step.forward_seq,
            db_conn=db_conn,
            trace_context=trace_context,
        )
    await flush_staged(saga, conn=db_conn)


async def _fail_reason_on_policy(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    event: Any,
    db_conn: BaseDBAsyncClient,
    error_code: ErrorCode,
    error_message: str,
) -> None:
    synthetic = StepFailedEvent(
        saga_trace_id=event.saga_trace_id,
        namespace=event.namespace,
        event_type=EventType.STEP_FAILED.value,
        step_span_id=event.step_span_id,
        error_code=error_code,
        error_details={"message": error_message},
        output=event.output,
        timing=event.timing,
        usage=event.usage,
    )
    # Written by the failure transition's single step UPDATE.
    stage_fields(step, "execution_timing", "execution_usage")
    await _apply_step_failure_lifecycle(saga, step, synthetic, db_conn)


def _step_declares_policy(step: SagaStepInstance, policy_name: str) -> bool:
    return bool(policy_name) or bool(getattr(step, "policy_artifact_id", None))


async def _maybe_stop_reason_on_policy(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    event: Any,
    db_conn: BaseDBAsyncClient,
    trace_ctx: dict[str, Any] | None,
) -> bool:
    """Run after_reason policy gate; return True if the step failed and handling should stop."""
    if step.step_kind != "reason":
        return False
    pn = str(step.policy_name or "").strip()
    if not _step_declares_policy(step, pn):
        return False
    pd = await load_policy_definition_for_step(step, conn=db_conn)
    if not step_has_policy_gate(policy_name=pn, policy_definition=pd):
        return False
    policy_start = time.perf_counter()
    gate = await run_policy_gate(
        policy_name=pn,
        phase=POLICY_PHASE_AFTER_REASON,
        binding=_policy_binding(
            phase=POLICY_PHASE_AFTER_REASON,
            saga=saga,
            step=step,
            arguments=step.resolved_arguments or {},
            output=event.output,
        ),
        denial_code=ErrorCode.POLICY_REASON_DENIED.value,
        namespace=event.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=step.span_id,
        conn=db_conn,
        trace_context=trace_ctx,
        policy_definition=pd,
    )
    add_engine_bucket_ms(step, bucket="policy_ms", ms=elapsed_ms(policy_start))
    if gate.outcome == PolicyGateOutcome.ERRORED:
        logger.warning(
            "after_reason policy evaluation failed for step %s; failing the step: %s",
            event.step_span_id,
            gate.error_message,
        )
        await _fail_reason_on_policy(
            saga=saga,
            step=step,
            event=event,
            db_conn=db_conn,
            error_code=ErrorCode.POLICY_EVALUATION_FAILED,
            error_message=gate.error_message or "policy evaluation failed",
        )
        return True
    if gate.outcome == PolicyGateOutcome.DENIED:
        await _fail_reason_on_policy(
            saga=saga,
            step=step,
            event=event,
            db_conn=db_conn,
            error_code=ErrorCode.POLICY_REASON_DENIED,
            error_message="policy cel returned false; reason output not allowed",
        )
        return True
    return False


async def _ignore_stale_step_completed(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    event: StepCompletedIngestEvent,
    db_conn: BaseDBAsyncClient,
) -> bool:
    """Return True when STEP_COMPLETED must be ignored (hold or non-IN_PROGRESS)."""
    if saga.status == SagaStatus.AWAITING_RECOVERY:
        logger.info(
            "Ignored late STEP_COMPLETED for step %s: saga is AWAITING_RECOVERY",
            event.step_span_id,
        )
        await _notify_skipped_ingest(
            event,
            dedup_reason="awaiting_recovery",
            conn=db_conn,
        )
        return True
    if step.status != StepStatus.IN_PROGRESS:
        logger.info(
            "Ignored late STEP_COMPLETED for step %s (status %s)",
            event.step_span_id,
            status_value(step.status),
        )
        await _notify_skipped_ingest(
            event,
            dedup_reason="late_step_state",
            conn=db_conn,
        )
        return True
    return False


async def _fail_step_completed_on_output_schema(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    event: StepCompletedIngestEvent,
    db_conn: BaseDBAsyncClient,
) -> bool:
    """Validate output_schema when present; on failure run lifecycle and return True."""
    if not getattr(step, "output_schema_artifact_id", None):
        return False
    schema = await load_output_schema_for_step(step, conn=db_conn)
    if not schema:
        return False
    try:
        validate_business_data_schema(
            event.output,
            schema,
            f"Step {step.step_id} output",
        )
    except Exception as e:
        logger.warning(
            "Step %s output failed schema validation; failing the step: %s",
            event.step_span_id,
            e,
        )
        synthetic = StepFailedEvent(
            saga_trace_id=event.saga_trace_id,
            namespace=event.namespace,
            event_type=EventType.STEP_FAILED.value,
            step_span_id=event.step_span_id,
            error_code=ErrorCode.OUTPUT_SCHEMA_VALIDATION_FAILED,
            error_details={"message": str(e)},
            output=event.output,
            timing=event.timing,
            usage=event.usage,
        )
        await _apply_step_failure_lifecycle(saga, step, synthetic, db_conn)
        return True
    return False


async def _maybe_hold_reason_hitl_on_completed(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    event: StepCompletedIngestEvent,
    db_conn: BaseDBAsyncClient,
    trace_ctx: dict[str, Any],
) -> bool:
    """Enter HITL hold for reason steps; return True when held."""
    if not (step.hitl_required and step.step_kind == "reason"):
        return False
    output_for_review = event.output if isinstance(event.output, dict) else {}
    # Timing/usage merged at ingest are written by the hold's single step UPDATE.
    stage_fields(step, "execution_timing", "execution_usage")
    await _enter_hitl_hold(
        saga,
        step,
        db_conn=db_conn,
        trace_context=trace_ctx,
        review_subject="output",
        pending_payload=output_for_review,
    )
    logger.info(
        "Step %s held for human review of its output",
        event.step_span_id,
        extra={"step_span_id": event.step_span_id, "saga_status": "AWAITING_HUMAN"},
    )
    return True


@trace_step()
async def handle_step_completed(
    saga: SagaInstance,
    event: StepCompletedIngestEvent,
    db_conn: BaseDBAsyncClient,
) -> None:
    """Worker finished the agentic step: validate output_schema if present, mark COMPLETED, merge context, trigger next or complete.

    Args:
        saga: Locked saga instance.
        event: STEP_COMPLETED payload (step_span_id, output).
        db_conn: Transaction connection.

    Returns:
        None. Late events for non-IN_PROGRESS step are ignored.
    """
    if not saga:
        logger.error("Missing saga.")
        return

    step = (
        await SagaStepInstance.filter(
            span_id=event.step_span_id,
            saga_trace_id=saga.trace_id,
        )
        .using_db(db_conn)
        .select_for_update()
        .first()
    )

    if not step:
        logger.error("%s for unknown step %s", event.event_type, event.step_span_id)
        return

    if await _ignore_stale_step_completed(saga=saga, step=step, event=event, db_conn=db_conn):
        return

    await merge_step_timing_if_needed(step, worker_timing=event.timing, conn=db_conn)
    await merge_step_usage_if_needed(step, worker_usage=event.usage, conn=db_conn)

    if await _fail_step_completed_on_output_schema(
        saga=saga, step=step, event=event, db_conn=db_conn
    ):
        return

    trace_ctx = _ingest_trace_context(event)
    if await _maybe_stop_reason_on_policy(
        saga=saga,
        step=step,
        event=event,
        db_conn=db_conn,
        trace_ctx=trace_ctx,
    ):
        return

    if await _maybe_hold_reason_hitl_on_completed(
        saga=saga,
        step=step,
        event=event,
        db_conn=db_conn,
        trace_ctx=trace_ctx,
    ):
        return

    await _finalize_step_output_and_advance(
        saga,
        step,
        event.output,
        db_conn=db_conn,
        trace_context=trace_ctx,
    )


@trace_step()
async def handle_hitl_approved(
    saga: SagaInstance,
    event: HumanApprovedIngestEvent,
    db_conn: BaseDBAsyncClient,
) -> None:
    """Resume a HITL-held reason or commit step after approval."""
    step = (
        await SagaStepInstance.filter(
            span_id=event.step_span_id,
            saga_trace_id=saga.trace_id,
        )
        .using_db(db_conn)
        .select_for_update()
        .first()
    )

    if not step:
        logger.error("%s for unknown step %s", event.event_type, event.step_span_id)
        return

    if step.status == StepStatus.COMPLETED:
        logger.info("Ignored duplicate HUMAN_APPROVED for step %s", event.step_span_id)
        return

    if step.status != StepStatus.AWAITING_HUMAN:
        logger.info(
            "Ignored HUMAN_APPROVED for step %s: not awaiting review (status %s)",
            event.step_span_id,
            status_value(step.status),
        )
        return

    trace_ctx = _ingest_trace_context(event)

    if step.step_kind == "commit":
        tool_specs = step.tools_allow or []
        resource_specs = step.resources_allow or []
        if not isinstance(resource_specs, list):
            resource_specs = []
        if not isinstance(tool_specs, list) or len(tool_specs) != 1:
            synthetic = StepFailedEvent(
                saga_trace_id=event.saga_trace_id,
                namespace=event.namespace,
                event_type=EventType.STEP_FAILED.value,
                step_span_id=event.step_span_id,
                error_code=ErrorCode.VALIDATION_ERROR,
                error_details={"message": "Commit step must have exactly one tool in tools_allow"},
            )
            await _apply_step_failure_lifecycle(saga, step, synthetic, db_conn)
            return

        commit_args = step.resolved_arguments or {}
        if not isinstance(commit_args, dict):
            commit_args = {}
        output_override = event.output is not None
        await get_registry().engine.on_hitl_approved(
            saga=saga,
            step=step,
            conn=db_conn,
            trace_context=trace_ctx,
            namespace=event.namespace,
            saga_trace_id=saga.trace_id,
            step_span_id=step.span_id,
            step_kind="commit",
            output_override=output_override,
            effective_output=commit_args,
            pending_output=commit_args if output_override else None,
        )

        command = DoCommitCommand(
            type=CommandType.DO_COMMIT,
            namespace=saga.namespace,
            saga_trace_id=saga.trace_id,
            step_span_id=step.span_id,
            worker_name=step.worker,
            worker_version=step.worker_version,
            idempotency_key=step.idempotency_key,
            arguments=commit_args,
            tool_specs=slim_tool_specs(tool_specs),
            resource_specs=resource_specs,
        )
        step_from = status_value(step.status)
        await _resume_saga_running_from_hitl(
            saga,
            db_conn=db_conn,
            trace_context=trace_ctx,
            reason="hitl_approved_commit",
        )
        await get_registry().engine.on_step_transition(
            saga=saga,
            step=step,
            from_status=step_from,
            to_status=status_value(StepStatus.IN_PROGRESS),
            conn=db_conn,
            trace_context=trace_ctx,
            event_type=AuditEngineEventType.STEP_RESUMED_FROM_HITL,
            reason="hitl_approved_commit",
        )
        step.status = StepStatus.IN_PROGRESS
        step.pending_review_payload = None
        await save_fields(step, conn=db_conn, fields=["status", "pending_review_payload"])
        await emit_saga_event(
            topic=TOPIC_WORKER_COMMANDS,
            event_type=CommandType.DO_COMMIT.value,
            payload_schema=command,
            conn=db_conn,
        )
        await get_registry().engine.on_step_scheduled(
            saga=saga,
            step=step,
            conn=db_conn,
            trace_context=trace_ctx,
        )
        await get_registry().engine.on_step_started(
            saga=saga,
            step=step,
            conn=db_conn,
            trace_context=trace_ctx,
            from_status=StepStatus.AWAITING_HUMAN,
        )
        logger.info(
            "Queued DO_COMMIT for approved step %s",
            step.span_id,
            extra={"step_span_id": step.span_id, "command": "DO_COMMIT"},
        )
        return

    output = event.output if event.output is not None else step.pending_review_payload
    if output is None:
        logger.error("Ignored HUMAN_APPROVED for step %s: no output to approve", event.step_span_id)
        return

    schema = (
        await load_output_schema_for_step(step, conn=db_conn)
        if getattr(step, "output_schema_artifact_id", None)
        else None
    )
    if schema:
        try:
            validate_business_data_schema(
                output,
                schema,
                f"Step {step.step_id} output",
            )
        except Exception as e:
            logger.warning(
                "Approved output of step %s failed schema validation; failing the step: %s",
                event.step_span_id,
                e,
            )
            synthetic = StepFailedEvent(
                saga_trace_id=event.saga_trace_id,
                namespace=event.namespace,
                event_type=EventType.STEP_FAILED.value,
                step_span_id=event.step_span_id,
                error_code=ErrorCode.OUTPUT_SCHEMA_VALIDATION_FAILED,
                error_details={"message": str(e)},
                output=output,
            )
            await _apply_step_failure_lifecycle(saga, step, synthetic, db_conn)
            return

    output_override = event.output is not None
    pending_output = (
        step.pending_review_payload if isinstance(step.pending_review_payload, dict) else {}
    )
    effective_output = output if isinstance(output, dict) else {}
    await get_registry().engine.on_hitl_approved(
        saga=saga,
        step=step,
        conn=db_conn,
        trace_context=trace_ctx,
        namespace=event.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=step.span_id,
        step_kind="reason",
        output_override=output_override,
        effective_output=effective_output,
        pending_output=pending_output if output_override else None,
    )

    await _finalize_step_output_and_advance(
        saga,
        step,
        output,
        db_conn=db_conn,
        trace_context=trace_ctx,
    )


@trace_step()
async def handle_human_rejected(
    saga: SagaInstance,
    event: HumanRejectedIngestEvent,
    db_conn: BaseDBAsyncClient,
) -> None:
    """Treat HITL rejection as a clean step failure."""
    step = (
        await SagaStepInstance.filter(
            span_id=event.step_span_id,
            saga_trace_id=saga.trace_id,
        )
        .using_db(db_conn)
        .select_for_update()
        .first()
    )

    if not step:
        logger.error("%s for unknown step %s", event.event_type, event.step_span_id)
        return

    if step.status != StepStatus.AWAITING_HUMAN:
        logger.info(
            "Ignored HUMAN_REJECTED for step %s: not awaiting review (status %s)",
            event.step_span_id,
            status_value(step.status),
        )
        return

    details = event.error_details or {}
    rejection_message = details.get("message")
    rejection_reason = str(rejection_message) if rejection_message is not None else None
    await get_registry().engine.on_hitl_rejected(
        saga=saga,
        step=step,
        conn=db_conn,
        trace_context=_ingest_trace_context(event),
        namespace=event.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=step.span_id,
        error_code=ErrorCode.HUMAN_REJECTED.value,
        rejection_reason=rejection_reason,
    )
    synthetic = StepFailedEvent(
        saga_trace_id=event.saga_trace_id,
        namespace=event.namespace,
        event_type=EventType.STEP_FAILED.value,
        step_span_id=event.step_span_id,
        error_code=ErrorCode.HUMAN_REJECTED,
        error_details=details,
        output=step.pending_review_payload,
    )
    await _apply_step_failure_lifecycle(saga, step, synthetic, db_conn)


@trace_step()
async def handle_human_retry(
    saga: SagaInstance,
    event: HumanRetryIngestEvent,
    db_conn: BaseDBAsyncClient,
) -> None:
    """Re-queue worker execution for a HITL-held step; preserve upstream saga context."""
    step = (
        await SagaStepInstance.filter(
            span_id=event.step_span_id,
            saga_trace_id=saga.trace_id,
            compensates_span_id__isnull=True,
        )
        .using_db(db_conn)
        .select_for_update()
        .first()
    )
    if not step:
        logger.error("%s for unknown step %s", event.event_type, event.step_span_id)
        return

    if step.status != StepStatus.AWAITING_HUMAN:
        logger.info(
            "Ignored HUMAN_RETRY for step %s: not awaiting review (status %s)",
            event.step_span_id,
            status_value(step.status),
        )
        return

    if saga.status not in (SagaStatus.AWAITING_HUMAN, SagaStatus.RUNNING):
        logger.info(
            "Ignored HUMAN_RETRY for step %s: saga %s is %s",
            event.step_span_id,
            saga.trace_id,
            status_value(saga.status),
        )
        return

    try:
        assert_hitl_retry_allowed(step)
    except HitlRetryLimitError as e:
        logger.warning("Ignored HUMAN_RETRY for step %s: %s", event.step_span_id, e)
        return

    trace_ctx = _ingest_trace_context(event)
    guidance = getattr(event, "retry_guidance", None)
    if isinstance(guidance, str):
        guidance = guidance.strip() or None
    else:
        guidance = None

    # Step changes below are staged and written by trigger_step (same instance, passed as
    # ``locked_step``) in one UPDATE together with the dispatch fields.
    prior_worker_key = _reset_step_for_hitl_retry(step, saga.trace_id)
    await _clear_worker_result_ingest_dedup(
        saga.trace_id,
        step.span_id,
        namespace=saga.namespace,
        db_conn=db_conn,
    )

    step.hitl_retry_count = int(step.hitl_retry_count) + 1
    stage_fields(step, "hitl_retry_count")

    new_worker_key = step.idempotency_key
    await get_registry().engine.on_hitl_retry_requested(
        saga=saga,
        step=step,
        conn=db_conn,
        trace_context=trace_ctx,
        prior_idempotency_key=prior_worker_key,
        new_idempotency_key=new_worker_key,
        retry_guidance=guidance,
        attempt=int(step.hitl_retry_count),
        max_retries=step.hitl_max_retries,
    )

    step_from = status_value(StepStatus.AWAITING_HUMAN)
    await _resume_saga_running_from_hitl(
        saga,
        db_conn=db_conn,
        trace_context=trace_ctx,
        reason="human_retry",
        persist=False,  # staged: a re-hold writes AWAITING_HUMAN instead; else flushed below
    )
    await get_registry().engine.on_step_transition(
        saga=saga,
        step=step,
        from_status=step_from,
        to_status=status_value(StepStatus.IN_PROGRESS),
        conn=db_conn,
        trace_context=trace_ctx,
        event_type=AuditEngineEventType.STEP_RESUMED_FROM_HITL,
        reason="human_retry",
    )

    await trigger_step(
        saga,
        step.forward_seq,
        db_conn=db_conn,
        trace_context=trace_ctx,
        step_start_from_status=StepStatus.AWAITING_HUMAN,
        allow_from_awaiting_human=True,
        hitl_retry_guidance=guidance,
        locked_step=step,
    )
    await flush_staged(step, conn=db_conn)  # no-op: trigger_step already wrote the reset
    await flush_staged(saga, conn=db_conn)


def nothing_to_unwind(step: SagaStepInstance) -> bool:
    """True when the saga's first step failed and left nothing of its own to undo."""
    return step.forward_seq == 0 and not forward_needs_undo(step)


async def fail_saga_at_first_step(
    saga: SagaInstance,
    step: SagaStepInstance,
    db_conn: BaseDBAsyncClient,
    *,
    trace_ctx: dict[str, Any],
) -> None:
    """Mark saga FAILED when there is ``nothing_to_unwind``."""
    logger.info(
        "Saga %s failed at step %s (forward_seq=%s); nothing to compensate",
        saga.trace_id,
        step.span_id,
        step.forward_seq,
        extra={"saga_status": "FAILED", "step_span_id": step.span_id},
    )
    prior_saga_status = saga.status
    saga.status = SagaStatus.FAILED
    await save_fields(saga, conn=db_conn, fields=["status"])
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=status_value(prior_saga_status),
        to_status=status_value(SagaStatus.FAILED),
        conn=db_conn,
        trace_context=trace_ctx,
        event_type=AuditEngineEventType.SAGA_FAILED,
        reason="step_failed_at_start",
    )
    await _notify_unreachable_steps_skipped(
        saga,
        reason="step_failed_at_start",
        db_conn=db_conn,
        trace_context=trace_ctx,
    )
    failed_payload = SagaEventPayload(
        namespace=saga.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=None,
        status="SAGA_FAILED",
        output={
            "reason": "step_failed_at_start",
            "step_span_id": step.span_id,
            "step_order": step.order_index,
            "forward_seq": step.forward_seq,
            "error_code": step.error_code,
            "error_details": step.error_details,
            "failed_at": str(datetime.now(UTC)),
        },
    )
    await emit_saga_event(
        topic=TOPIC_ORCHESTRATOR_EVENTS,
        event_type=EventType.SAGA_FAILED.value,
        payload_schema=failed_payload,
        conn=db_conn,
    )
    from engine.child_sagas import on_child_saga_terminal

    await on_child_saga_terminal(saga, db_conn, trace_context=trace_ctx)


async def _apply_step_failure_lifecycle(
    saga: SagaInstance,
    step: SagaStepInstance,
    event: StepFailedEvent,
    db_conn: BaseDBAsyncClient,
    *,
    trace_context: dict[str, Any] | None = None,
) -> None:
    """Apply step failure status, audit hooks, and compensation using a locked step row.

    Caller must already hold ``step`` under ``select_for_update`` in ``db_conn``.
    """
    trace_ctx = trace_context if trace_context is not None else _ingest_trace_context(event)
    await merge_step_timing_if_needed(step, worker_timing=event.timing, conn=db_conn)
    await merge_step_usage_if_needed(step, worker_usage=event.usage, conn=db_conn)

    logger.warning(
        "Step %s (forward_seq=%s) of saga %s failed",
        step.span_id,
        step.forward_seq,
        saga.trace_id,
        extra={
            "step_span_id": step.span_id,
            "forward_seq": step.forward_seq,
            "error_code": event.error_code,
        },
    )
    from_status = status_value(step.status)
    step.status = StepStatus.FAILED
    step.error_code = event.error_code
    step.error_details = event.error_details or {}
    if step.end_time is None:
        step.end_time = datetime.now(UTC)
    # Also writes anything staged earlier in this transition (e.g. dispatch fields when
    # scheduling fails, policy/when timing) — one UPDATE for the whole failure.
    await save_fields(
        step,
        conn=db_conn,
        fields=[
            "status",
            "error_code",
            "error_details",
            "end_time",
            "execution_timing",
            "pending_engine_timing",
            "execution_usage",
        ],
    )
    await get_registry().engine.on_step_transition(
        saga=saga,
        step=step,
        from_status=from_status,
        to_status=status_value(step.status),
        conn=db_conn,
        trace_context=trace_ctx,
        event_type=(
            AuditEngineEventType.STEP_TIMED_OUT
            if event.error_code == ErrorCode.STEP_TIMEOUT
            else AuditEngineEventType.STEP_FAILED
        ),
        error_code=str(event.error_code),
    )

    if step.on_failure_strategy == "await_operator":
        prior_saga_status = saga.status
        saga.status = SagaStatus.AWAITING_RECOVERY
        await save_fields(saga, conn=db_conn, fields=["status"])
        await get_registry().engine.on_saga_transition(
            saga=saga,
            from_status=status_value(prior_saga_status),
            to_status=status_value(SagaStatus.AWAITING_RECOVERY),
            conn=db_conn,
            trace_context=trace_ctx,
            event_type=AuditEngineEventType.SAGA_AWAITING_RECOVERY,
            reason="await_operator",
        )
        logger.info(
            "Saga %s held for operator recovery after step %s failed (await_operator)",
            saga.trace_id,
            step.span_id,
            extra={"saga_status": "AWAITING_RECOVERY", "step_span_id": step.span_id},
        )
        return

    if nothing_to_unwind(step):
        await fail_saga_at_first_step(saga, step, db_conn, trace_ctx=trace_ctx)
        return

    logger.info(
        "Saga %s compensating from forward_seq=%s",
        saga.trace_id,
        step.forward_seq,
        extra={"saga_status": "COMPENSATING", "forward_seq": step.forward_seq},
    )
    prior_saga_status = saga.status
    saga.status = SagaStatus.COMPENSATING
    # Staged: if the walk finishes immediately (nothing to undo) the COMPENSATED / FAILED
    # write carries it; otherwise the flush below writes COMPENSATING. One saga UPDATE.
    stage_fields(saga, "status")
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=status_value(prior_saga_status),
        to_status=status_value(SagaStatus.COMPENSATING),
        conn=db_conn,
        trace_context=trace_ctx,
        event_type=AuditEngineEventType.SAGA_COMPENSATING,
    )
    await trigger_compensation(
        saga,
        forward_seq=step.forward_seq,
        db_conn=db_conn,
        trace_context=trace_ctx,
    )
    await flush_staged(saga, conn=db_conn)


@trace_step()
async def handle_step_failed(
    saga: SagaInstance, event: StepFailedEvent, db_conn: BaseDBAsyncClient
):
    """Handle STEP_FAILED ingest: lock step, dedupe, then run failure lifecycle.

    Marks the step FAILED, then walks back from it, undoing what may have acted. If it is the
    first step and never acted, marks saga FAILED and emits SAGA_FAILED.

    Args:
        saga: Locked saga instance.
        event: Step failure event (step_span_id, error_code, error_details, output).
        db_conn: Transaction connection.

    Returns:
        None. Duplicate events for already terminal step are ignored.
    """
    if not saga:
        logger.error("Missing saga.")
        return

    step = (
        await SagaStepInstance.filter(span_id=event.step_span_id, saga_trace_id=saga.trace_id)
        .using_db(db_conn)
        .select_for_update()
        .first()
    )

    if not step:
        logger.error("%s for unknown step %s", event.event_type, event.step_span_id)
        return

    if saga.status == SagaStatus.AWAITING_RECOVERY:
        logger.info(
            "Ignored late STEP_FAILED for step %s: saga is AWAITING_RECOVERY",
            event.step_span_id,
        )
        await _notify_skipped_ingest(
            event,
            dedup_reason="awaiting_recovery",
            conn=db_conn,
        )
        return

    if step.status == StepStatus.COMPLETED:
        # Late failure for a step whose completion was already applied (e.g. a redelivered
        # command whose retry failed, or a timeout racing the result). Its output is merged and
        # the next step may already be dispatched: failing the saga now would strand that step
        # outside compensation. Mirrors ``_ignore_stale_step_completed``.
        logger.warning(
            "Ignored late STEP_FAILED for step %s (already COMPLETED).", event.step_span_id
        )
        await _notify_skipped_ingest(
            event,
            dedup_reason="late_step_state",
            conn=db_conn,
        )
        return

    if step.status in (StepStatus.COMPENSATING, StepStatus.COMPENSATED, StepStatus.FAILED):
        logger.info(
            "Ignored duplicate STEP_FAILED for step %s (status %s)",
            step.span_id,
            status_value(step.status),
        )
        await _notify_skipped_ingest(
            event,
            dedup_reason="terminal_step_state",
            conn=db_conn,
        )
        return

    await _apply_step_failure_lifecycle(saga, step, event, db_conn)


async def _ignore_worker_result_for_spawn_undo(
    step: SagaStepInstance,
    event: StepCompensatedIngestEvent | CompensationFailedIngestEvent,
    *,
    db_conn: BaseDBAsyncClient,
) -> bool:
    """True (and logged) when a worker undo result targets a spawn's undo row.

    A spawn's undo row is engine-side: no worker command is sent for it, and only the engine
    completes it, when the spawned children are terminal (``maybe_resume_spawn_compensation``).
    """
    if step.compensates_span_id is None or step.step_kind != "spawn_sagas":
        return False
    logger.warning(
        "%s ignored for spawn undo row %s: spawn compensation completes when its children do.",
        event.event_type,
        event.step_span_id,
    )
    await _notify_skipped_ingest(event, dedup_reason="spawn_undo_engine_owned", conn=db_conn)
    return True


@trace_step()
async def handle_compensation_completed(
    saga: SagaInstance, event: StepCompensatedIngestEvent, db_conn: BaseDBAsyncClient
):
    """Compensation step finished; trigger previous step's compensation or mark saga COMPENSATED.

    ``STEP_COMPENSATED`` must reference the **compensation execution** row (``compensates_span_id``
    set, status ``COMPENSATING``).

    Args:
        saga: Locked saga instance.
        event: STEP_COMPENSATED payload (step_span_id, output).
        db_conn: Transaction connection.

    Returns:
        None. Already-compensated step is ignored (idempotent).
    """
    if not saga:
        logger.error("Missing saga.")
        return

    step = (
        await SagaStepInstance.filter(span_id=event.step_span_id, saga_trace_id=saga.trace_id)
        .using_db(db_conn)
        .select_for_update()
        .first()
    )

    if not step:
        logger.error("%s for unknown step %s", event.event_type, event.step_span_id)
        return

    if step.status == StepStatus.COMPENSATED:
        logger.info("Ignored duplicate STEP_COMPENSATED for step %s", event.step_span_id)
        await _notify_skipped_ingest(
            event,
            dedup_reason="already_compensated",
            conn=db_conn,
        )
        return

    if step.compensates_span_id is None:
        logger.warning(
            "STEP_COMPENSATED ignored for forward row %s (expected compensation row).",
            event.step_span_id,
        )
        return

    if await _ignore_worker_result_for_spawn_undo(step, event, db_conn=db_conn):
        return

    if step.status != StepStatus.COMPENSATING:
        logger.info(
            "Ignored late STEP_COMPENSATED for undo step %s (status %s)",
            event.step_span_id,
            status_value(step.status),
        )
        return

    trace_ctx = _ingest_trace_context(event)
    await finalize_step_execution_timing(step, worker_timing=event.timing, conn=db_conn)
    await finalize_step_execution_usage(step, worker_usage=event.usage, conn=db_conn)
    from_status = status_value(step.status)
    step.status = StepStatus.COMPENSATED
    step.end_time = datetime.now(UTC)
    step.output_payload = event.output
    await save_fields(
        step,
        conn=db_conn,
        fields=[
            "status",
            "end_time",
            "output_payload",
            "execution_timing",
            "pending_engine_timing",
            "execution_usage",
        ],
    )
    output_hash = None
    if isinstance(event.output, dict):
        output_hash = hash_canonical_dict(event.output)
    await get_registry().engine.on_step_transition(
        saga=saga,
        step=step,
        from_status=from_status,
        to_status=status_value(StepStatus.COMPENSATED),
        conn=db_conn,
        trace_context=trace_ctx,
        event_type=AuditEngineEventType.STEP_COMPENSATED,
        output_hash=output_hash,
    )

    logger.info(
        "Step %s (forward_seq=%s) compensated",
        step.step_id,
        step.forward_seq,
        extra={"step_span_id": step.span_id, "forward_seq": step.forward_seq},
    )

    await _advance_lifo_compensation(
        saga,
        step.forward_seq - 1,
        db_conn=db_conn,
        trace_context=trace_ctx,
    )


@trace_step()
async def handle_compensation_failed(
    saga: SagaInstance,
    event: CompensationFailedIngestEvent,
    db_conn: BaseDBAsyncClient,
) -> None:
    """Worker reported compensation step failed: mark step and saga FAILED, emit SAGA_FAILED.

    Args:
        saga: Locked saga instance.
        event: COMPENSATION_FAILED payload (step_span_id, error_details).
        db_conn: Transaction connection.

    Returns:
        None.
    """
    if not saga:
        logger.error("Missing saga.")
        return

    step = (
        await SagaStepInstance.filter(
            span_id=event.step_span_id,
            saga_trace_id=saga.trace_id,
        )
        .using_db(db_conn)
        .select_for_update()
        .first()
    )

    if step and await _ignore_worker_result_for_spawn_undo(step, event, db_conn=db_conn):
        return

    if step and step.status in (StepStatus.COMPENSATED, StepStatus.SKIPPED):
        logger.info(
            "Ignored late COMPENSATION_FAILED for undo step %s (status %s)",
            event.step_span_id,
            status_value(step.status),
        )
        return

    trace_ctx = _ingest_trace_context(event)
    if step:
        await finalize_step_execution_timing(step, worker_timing=event.timing, conn=db_conn)
        await finalize_step_execution_usage(step, worker_usage=event.usage, conn=db_conn)
        from_status = status_value(step.status)
        step.status = StepStatus.FAILED
        step.end_time = datetime.now(UTC)
        step.error_code = event.error_code
        step.error_details = event.error_details or {}
        await save_fields(
            step,
            conn=db_conn,
            fields=[
                "status",
                "end_time",
                "error_code",
                "error_details",
                "execution_timing",
                "pending_engine_timing",
                "execution_usage",
            ],
        )
        await get_registry().engine.on_step_transition(
            saga=saga,
            step=step,
            from_status=from_status,
            to_status=status_value(StepStatus.FAILED),
            conn=db_conn,
            trace_context=trace_ctx,
            event_type=AuditEngineEventType.STEP_FAILED,
            error_code=str(event.error_code),
            reason="compensation_failed",
        )

    logger.warning(
        "Saga %s failed: undo step %s failed",
        saga.trace_id,
        event.step_span_id,
        extra={"saga_status": "FAILED", "step_span_id": event.step_span_id},
    )

    await _emit_saga_failed_from_compensation(
        saga,
        db_conn=db_conn,
        trace_context=trace_ctx,
        reason="compensation_failed",
        step_span_id=event.step_span_id,
        error_code=event.error_code,
        error_details=event.error_details or {},
    )


@trace_step()
async def handle_saga_completion(
    saga: SagaInstance,
    db_conn: BaseDBAsyncClient,
    *,
    trace_context: dict[str, Any] | None = None,
) -> None:
    """Mark saga COMPLETED and emit SAGA_COMPLETED. Idempotent if already COMPLETED.

    Args:
        saga: Saga instance (not necessarily locked).
        db_conn: DB connection for save and emit.

    Returns:
        None.
    """
    if saga.status == SagaStatus.COMPLETED:
        logger.debug("Saga %s already COMPLETED; skipping.", saga.trace_id)
        return
    logger.info("Saga %s completed", saga.trace_id, extra={"saga_status": "COMPLETED"})
    prior_saga_status = saga.status
    saga.status = SagaStatus.COMPLETED
    await save_fields(saga, conn=db_conn, fields=["status"])
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=status_value(prior_saga_status),
        to_status=status_value(SagaStatus.COMPLETED),
        conn=db_conn,
        trace_context=trace_context,
        event_type=AuditEngineEventType.SAGA_COMPLETED,
    )
    await _notify_unreachable_steps_skipped(
        saga,
        reason="saga_completed",
        db_conn=db_conn,
        trace_context=trace_context,
    )
    completed_at = datetime.now(UTC)
    final_payload = SagaEventPayload(
        namespace=saga.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=None,
        status="SAGA_COMPLETED",
        output={
            "completed_at": str(completed_at),
            "outcome": "Success",
        },
    )
    await emit_saga_event(
        topic=TOPIC_ORCHESTRATOR_EVENTS,
        event_type="SAGA_COMPLETED",
        payload_schema=final_payload,
        conn=db_conn,
    )
    from engine.child_sagas import on_child_saga_terminal

    await on_child_saga_terminal(saga, db_conn, trace_context=trace_context)


def _step_tool_and_resource_specs(
    step: SagaStepInstance,
) -> tuple[list[dict[str, Any]], list[Any], list[dict[str, Any]]]:
    tool_specs = step.tools_allow or []
    if not isinstance(tool_specs, list):
        tool_specs = []
    resource_specs = step.resources_allow or []
    if not isinstance(resource_specs, list):
        resource_specs = []
    skill_specs = getattr(step, "skills_allow", None) or []
    if not isinstance(skill_specs, list):
        skill_specs = []
    return tool_specs, resource_specs, skill_specs


async def _fail_commit_on_policy(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    db_conn: BaseDBAsyncClient,
    schedule_acc: EngineTimingAccumulator | None,
    error_code: ErrorCode,
    error_message: str,
) -> bool:
    if schedule_acc is not None and apply_schedule_engine_timing_on_policy_denial(
        step, schedule_acc
    ):
        stage_fields(step, "execution_timing")  # written by the failure transition's UPDATE
    synthetic = StepFailedEvent(
        saga_trace_id=saga.trace_id,
        namespace=saga.namespace,
        event_type=EventType.STEP_FAILED.value,
        step_span_id=step.span_id,
        error_code=error_code,
        error_details={"message": error_message},
    )
    await _apply_step_failure_lifecycle(saga, step, synthetic, db_conn)
    return True


async def _commit_policy_stopped_step(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    worker_args: dict[str, Any],
    tool_specs: list[dict[str, Any]],
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
    schedule_acc: EngineTimingAccumulator | None = None,
) -> bool:
    pn = (step.policy_name or "").strip()
    if not _step_declares_policy(step, pn):
        return False
    pd = await load_policy_definition_for_step(step, conn=db_conn)
    if not step_has_policy_gate(policy_name=pn, policy_definition=pd):
        return False
    policy_start = time.perf_counter()
    gate = await run_policy_gate(
        policy_name=pn,
        phase=POLICY_PHASE_BEFORE_COMMIT,
        binding=_policy_binding(
            phase=POLICY_PHASE_BEFORE_COMMIT,
            saga=saga,
            step=step,
            arguments=worker_args,
            tool_specs=tool_specs,
        ),
        denial_code=ErrorCode.POLICY_COMMIT_DENIED.value,
        namespace=saga.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=step.span_id,
        conn=db_conn,
        trace_context=trace_context,
        policy_definition=pd,
    )
    if schedule_acc is not None:
        schedule_acc.add_ms("policy_ms", elapsed_ms(policy_start))
    if gate.outcome == PolicyGateOutcome.ERRORED:
        return await _fail_commit_on_policy(
            saga=saga,
            step=step,
            db_conn=db_conn,
            schedule_acc=schedule_acc,
            error_code=ErrorCode.POLICY_EVALUATION_FAILED,
            error_message=gate.error_message or "policy evaluation failed",
        )
    if gate.outcome == PolicyGateOutcome.DENIED:
        return await _fail_commit_on_policy(
            saga=saga,
            step=step,
            db_conn=db_conn,
            schedule_acc=schedule_acc,
            error_code=ErrorCode.POLICY_COMMIT_DENIED,
            error_message="policy cel returned false; commit not allowed",
        )
    return False


async def _hold_commit_step_for_hitl(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    worker_args: dict[str, Any],
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
    schedule_acc: EngineTimingAccumulator | None = None,
) -> None:
    """Hold a commit step for review of its resolved arguments.

    Closes schedule timing and merges it into ``execution_timing`` before the hold write so
    dispatch fields, hold state, and timing share one UPDATE.
    """
    if schedule_acc is not None:
        schedule_acc.stop("schedule", bucket="schedule_ms")
        engine_buckets = schedule_acc.to_dict()
        if engine_buckets:
            from common.execution_timing import merge_execution_timing

            step.execution_timing = merge_execution_timing(
                engine=engine_buckets,
                existing=step.execution_timing if isinstance(step.execution_timing, dict) else None,
            )
    args_for_review = worker_args if isinstance(worker_args, dict) else {}
    await _enter_hitl_hold(
        saga,
        step,
        db_conn=db_conn,
        trace_context=trace_context,
        review_subject="arguments",
        pending_payload=args_for_review,
    )


async def _build_commit_worker_command(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    worker_args: dict[str, Any],
    tool_specs: list[dict[str, Any]],
    resource_specs: list[Any],
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
    schedule_acc: EngineTimingAccumulator | None = None,
) -> tuple[DoCommitCommand, str] | None:
    if len(tool_specs) != 1:
        raise ValueError(
            f"Commit step {step.span_id} must have exactly one tool in tools_allow; "
            f"got {len(tool_specs)}"
        )
    if await _commit_policy_stopped_step(
        saga=saga,
        step=step,
        worker_args=worker_args,
        tool_specs=tool_specs,
        db_conn=db_conn,
        trace_context=trace_context,
        schedule_acc=schedule_acc,
    ):
        return None
    if step.hitl_required:
        await _hold_commit_step_for_hitl(
            saga=saga,
            step=step,
            worker_args=worker_args,
            db_conn=db_conn,
            trace_context=trace_context,
            schedule_acc=schedule_acc,
        )
        return None
    cmd = DoCommitCommand(
        type=CommandType.DO_COMMIT,
        namespace=saga.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=step.span_id,
        worker_name=step.worker,
        worker_version=step.worker_version,
        idempotency_key=step.idempotency_key,
        arguments=step.resolved_arguments or {},
        tool_specs=slim_tool_specs(tool_specs),
        resource_specs=resource_specs,
    )
    return cmd, CommandType.DO_COMMIT.value


async def _require_frozen_prompt_definition(step: SagaStepInstance) -> str:
    if not step.prompt_ref:
        raise ValueError(
            f"Step {step.span_id} has no prompt_ref; "
            "file-based prompts are required for reason steps."
        )
    await load_prompt_template(step)
    return step.prompt_ref


def _skill_ids_from_specs(skill_specs: list[dict[str, Any]]) -> list[str]:
    return [
        str(s["name"]).strip()
        for s in skill_specs
        if isinstance(s, dict) and isinstance(s.get("name"), str) and s["name"].strip()
    ]


async def _require_frozen_skills_definition(
    step: SagaStepInstance, skill_specs: list[dict[str, Any]]
) -> None:
    skill_ids = _skill_ids_from_specs(skill_specs)
    if not skill_ids:
        return
    try:
        skills_def = await load_skills_definitions(step)
    except ValueError as e:
        raise ValueError(
            f"Step {step.span_id} has skills.allow but interned skill artifacts are missing: {e}"
        ) from e
    if not skills_def:
        raise ValueError(
            f"Step {step.span_id} has skills.allow but no skills_artifact_ids; "
            "step deploy must intern skill payloads."
        )
    missing, invalid = skills_coverage_gaps(skill_ids, skills_definition_by_name(skills_def))
    if not missing and not invalid:
        return
    parts: list[str] = []
    if missing:
        parts.append(f"missing embeds for {missing!r}")
    if invalid:
        parts.append(
            f"incomplete embeds for {invalid!r} (need non-empty string body and allowed_tools list)"
        )
    raise ValueError(
        f"Step {step.span_id} interned skills do not cover skills.allow: " + "; ".join(parts)
    )


async def _build_reason_worker_command(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    tool_specs: list[dict[str, Any]],
    resource_specs: list[Any],
    skill_specs: list[dict[str, Any]],
) -> tuple[DoStepCommand, str]:
    prompt_ref = await _require_frozen_prompt_definition(step)
    await _require_frozen_skills_definition(step, skill_specs)
    cmd = DoStepCommand(
        type=CommandType.DO_STEP,
        namespace=saga.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=step.span_id,
        worker_name=step.worker,
        worker_version=step.worker_version,
        idempotency_key=step.idempotency_key,
        prompt_ref=prompt_ref,
        arguments=step.resolved_arguments or {},
        tool_specs=slim_tool_specs(tool_specs),
        resource_specs=resource_specs,
        skill_specs=skill_specs,
    )
    return cmd, CommandType.DO_STEP.value


async def _build_forward_worker_command(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    worker_args: dict[str, Any],
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
    schedule_acc: EngineTimingAccumulator | None = None,
) -> tuple[DoStepCommand | DoCommitCommand, str] | None:
    tool_specs, resource_specs, skill_specs = _step_tool_and_resource_specs(step)
    if step.step_kind not in WORKER_STEP_KINDS:
        raise ValueError(
            f"Step {step.span_id} has invalid step_kind for worker dispatch: "
            f"{step.step_kind!r}; expected one of {sorted(WORKER_STEP_KINDS)!r}"
        )
    if step.step_kind == "commit":
        return await _build_commit_worker_command(
            saga=saga,
            step=step,
            worker_args=worker_args,
            tool_specs=tool_specs,
            resource_specs=resource_specs,
            db_conn=db_conn,
            trace_context=trace_context,
            schedule_acc=schedule_acc,
        )
    return await _build_reason_worker_command(
        saga=saga,
        step=step,
        tool_specs=tool_specs,
        resource_specs=resource_specs,
        skill_specs=skill_specs,
    )


async def _locked_forward_step(
    saga: SagaInstance,
    forward_seq: int,
    *,
    db_conn: BaseDBAsyncClient,
    locked_step: SagaStepInstance | None,
) -> SagaStepInstance | None:
    """Forward row for ``forward_seq`` under FOR UPDATE: the caller's locked row, or fetch it."""
    if locked_step is not None:
        if (
            locked_step.saga_trace_id != saga.trace_id
            or locked_step.forward_seq != forward_seq
            or locked_step.compensates_span_id is not None
        ):
            raise ValueError(
                f"locked_step {locked_step.span_id} is not forward_seq={forward_seq} "
                f"of saga {saga.trace_id}"
            )
        return locked_step
    return (
        await SagaStepInstance.filter(
            saga_trace_id=saga.trace_id,
            forward_seq=forward_seq,
            compensates_span_id__isnull=True,
        )
        .using_db(db_conn)
        .select_for_update()
        .first()
    )


def _trigger_blocked(
    step: SagaStepInstance,
    forward_seq: int,
    *,
    allow_from_awaiting_human: bool,
    allow_retry_in_progress: bool,
) -> bool:
    """True (and logged) when ``step``'s current status forbids (re)dispatch."""
    if step.status == StepStatus.COMPLETED:
        logger.warning(
            "Step forward_seq=%s is already %s. Ignoring trigger.",
            forward_seq,
            step.status,
        )
        return True
    if step.status == StepStatus.IN_PROGRESS and not (
        allow_from_awaiting_human or allow_retry_in_progress
    ):
        logger.warning(
            "Step forward_seq=%s is already %s. Ignoring trigger.",
            forward_seq,
            step.status,
        )
        return True
    if step.status == StepStatus.AWAITING_HUMAN and not allow_from_awaiting_human:
        logger.warning(
            "Step forward_seq=%s is AWAITING_HUMAN. Ignoring trigger (use HUMAN_RETRY).",
            forward_seq,
        )
        return True
    return False


async def _dispatch_engine_native_step(
    saga: SagaInstance,
    step: SagaStepInstance,
    *,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
    schedule_from: str,
) -> None:
    """Run spawn_sagas / join_sagas inline (no worker command)."""
    from engine.child_sagas import execute_spawn_sagas, park_or_complete_join

    # Child-saga orchestration runs nested savepoints and re-reads saga/step rows: persist
    # the IN_PROGRESS transition first rather than carrying it staged through that code.
    await flush_staged(step, conn=db_conn)
    await get_registry().engine.on_step_started(
        saga=saga,
        step=step,
        conn=db_conn,
        trace_context=trace_context,
        from_status=schedule_from,
    )
    if step.step_kind == "spawn_sagas":
        await execute_spawn_sagas(
            saga=saga,
            step=step,
            db_conn=db_conn,
            trace_context=trace_context,
        )
    elif step.step_kind == "join_sagas":
        await park_or_complete_join(
            saga=saga,
            step=step,
            db_conn=db_conn,
            trace_context=trace_context,
        )
    else:
        raise ValueError(f"Unsupported engine-native kind {step.step_kind!r}")


def _resolve_forward_worker_args(
    saga: SagaInstance,
    step: SagaStepInstance,
    *,
    hitl_retry_guidance: str | None,
) -> dict[str, Any]:
    """Resolve ``with`` bindings against saga context and validate them (raises ValueError)."""
    missing_from: dict[str, str] = {}
    worker_args = resolve_parameters_spec(
        step.parameters_spec or {},
        saga.context or {},
        missing_from=missing_from,
    )
    assert_jsonpath_bindings_resolved(step_id=step.step_id, missing_from=missing_from)
    validate_resolved_arguments_against_input_ports(
        step_id=step.step_id,
        resolved=worker_args,
        input_ports=step.input_ports if isinstance(step.input_ports, dict) else None,
    )
    if step.step_kind == "reason" and (int(step.hitl_retry_count) > 0 or hitl_retry_guidance):
        worker_args = merge_hitl_retry_into_arguments(
            worker_args,
            step,
            guidance_override=hitl_retry_guidance,
            attempt=int(step.hitl_retry_count),
        )
    return worker_args


async def _emit_forward_command(
    saga: SagaInstance,
    step: SagaStepInstance,
    *,
    command: DoStepCommand | DoCommitCommand,
    event_type: str,
    schedule_acc: EngineTimingAccumulator,
    schedule_from: str,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
) -> None:
    """Queue the worker command and write the dispatched step in a single UPDATE."""
    await emit_saga_event(
        topic=TOPIC_WORKER_COMMANDS,
        event_type=event_type,
        payload_schema=command,
        conn=db_conn,
    )
    logger.info(
        "Queued %s for step %s (forward_seq=%s)",
        event_type,
        step.span_id,
        step.forward_seq,
        extra={
            "command": event_type,
            "step_span_id": step.span_id,
            "forward_seq": step.forward_seq,
        },
    )
    apply_pending_engine_timing(
        step,
        engine_add=schedule_acc.to_dict(),
        dispatch_anchor=time.perf_counter(),
    )
    # status / started_at / resolved_arguments (+ anything the caller staged, e.g. a retry
    # reset) and the dispatch timing anchor: one UPDATE for the whole dispatch.
    await save_fields(step, conn=db_conn, fields=["pending_engine_timing"])
    await get_registry().engine.on_step_scheduled(
        saga=saga,
        step=step,
        conn=db_conn,
        trace_context=trace_context,
    )
    await get_registry().engine.on_step_started(
        saga=saga,
        step=step,
        conn=db_conn,
        trace_context=trace_context,
        from_status=schedule_from,
    )


async def _dispatch_forward_step(
    saga: SagaInstance,
    step: SagaStepInstance,
    forward_seq: int,
    *,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
    step_start_from_status: StepStatus | str | None,
    allow_from_awaiting_human: bool,
    allow_retry_in_progress: bool,
    hitl_retry_guidance: str | None,
    schedule_engine_add: dict[str, int] | None,
) -> None:
    """Body of ``trigger_step`` for a locked forward row (see there for the write contract)."""
    if _trigger_blocked(
        step,
        forward_seq,
        allow_from_awaiting_human=allow_from_awaiting_human,
        allow_retry_in_progress=allow_retry_in_progress,
    ):
        return

    schedule_from = status_value(
        step_start_from_status if step_start_from_status is not None else step.status
    )
    step.status = StepStatus.IN_PROGRESS
    step.started_at = datetime.now(UTC)
    stage_fields(step, "status", "started_at")

    schedule_acc = EngineTimingAccumulator()
    for key, val in (schedule_engine_add or {}).items():
        schedule_acc.add_ms(key, int(val))
    schedule_acc.start("schedule")

    try:
        if is_engine_native_kind(step.step_kind):
            schedule_acc.stop("schedule", bucket="schedule_ms")
            await _dispatch_engine_native_step(
                saga,
                step,
                db_conn=db_conn,
                trace_context=trace_context,
                schedule_from=schedule_from,
            )
            return
        worker_args = _resolve_forward_worker_args(
            saga, step, hitl_retry_guidance=hitl_retry_guidance
        )
        step.resolved_arguments = worker_args
        stage_fields(step, "resolved_arguments")
        # Policy denial / HITL hold write the step (incl. staged fields) themselves.
        built = await _build_forward_worker_command(
            saga=saga,
            step=step,
            worker_args=worker_args,
            db_conn=db_conn,
            trace_context=trace_context,
            schedule_acc=schedule_acc,
        )
    except (ValidationError, ValueError) as e:
        logger.warning(
            "Cannot build the worker command for step %s (forward_seq=%s); failing the step: %s",
            step.span_id,
            forward_seq,
            e,
        )
        synthetic = StepFailedEvent(
            saga_trace_id=saga.trace_id,
            namespace=saga.namespace,
            event_type=EventType.STEP_FAILED.value,
            step_span_id=step.span_id,
            error_code=ErrorCode.VALIDATION_ERROR,
            error_details={"message": str(e)},
        )
        await _apply_step_failure_lifecycle(saga, step, synthetic, db_conn)
        return
    schedule_acc.stop("schedule", bucket="schedule_ms")
    if built is None:
        return
    command, event_type = built
    await _emit_forward_command(
        saga,
        step,
        command=command,
        event_type=event_type,
        schedule_acc=schedule_acc,
        schedule_from=schedule_from,
        db_conn=db_conn,
        trace_context=trace_context,
    )


# --- ACTION TRIGGERS
@trace_step()
async def trigger_step(
    saga: SagaInstance,
    forward_seq: int,
    db_conn: BaseDBAsyncClient,
    *,
    trace_context: dict[str, Any] | None = None,
    step_start_from_status: StepStatus | str | None = None,
    allow_from_awaiting_human: bool = False,
    allow_retry_in_progress: bool = False,
    hitl_retry_guidance: str | None = None,
    schedule_engine_add: dict[str, int] | None = None,
    locked_step: SagaStepInstance | None = None,
) -> None:
    """Queue DO_STEP (reason) or DO_COMMIT (commit) for the step; set IN_PROGRESS.

    Caller must be inside a transaction (db_conn). Reason steps load prompt from
    PROMPTS_ROOT and validate template variables. Commit steps resolve parameters only.

    Step-row writes are coalesced (``engine.step_writes``): the step is written **once** per
    dispatch outcome — queued (status, started_at, resolved_arguments, timing anchor), held
    for HITL, or failed — including any fields the caller staged on ``locked_step`` (e.g. a
    HITL / operator retry reset). Anything still staged when dispatch returns early (ignored
    trigger, parked join) is flushed before returning.

    Args:
        saga: Saga instance (locked).
        forward_seq: Monotonic execution sequence of the step to run.
        db_conn: Transaction connection.
        locked_step: The forward row for ``forward_seq``, when the caller already holds it
            under ``SELECT … FOR UPDATE`` in ``db_conn`` (avoids re-fetching the row).
            Required when the caller staged changes on that row.

    Returns:
        None. No-op if step missing, already IN_PROGRESS, or COMPLETED. On
        prompt/validation error step is marked FAILED and no command is sent.

    Raises:
        ValueError: Reason step with no prompt_ref, or PROMPTS_ROOT/prompt load fails.
    """
    step_to_run = await _locked_forward_step(
        saga, forward_seq, db_conn=db_conn, locked_step=locked_step
    )

    if not step_to_run:
        logger.error(
            "Saga %s has no forward step at forward_seq=%s to dispatch",
            saga.trace_id,
            forward_seq,
        )
        return

    await _dispatch_forward_step(
        saga,
        step_to_run,
        forward_seq,
        db_conn=db_conn,
        trace_context=trace_context,
        step_start_from_status=step_start_from_status,
        allow_from_awaiting_human=allow_from_awaiting_human,
        allow_retry_in_progress=allow_retry_in_progress,
        hitl_retry_guidance=hitl_retry_guidance,
        schedule_engine_add=schedule_engine_add,
    )
    await flush_staged(step_to_run, conn=db_conn)


async def _finalize_saga_compensated(
    saga: SagaInstance,
    db_conn: BaseDBAsyncClient,
    *,
    trace_context: dict[str, Any] | None = None,
) -> None:
    logger.info("Saga %s compensated", saga.trace_id, extra={"saga_status": "COMPENSATED"})

    prior_saga_status = saga.status
    saga.status = SagaStatus.COMPENSATED
    await save_fields(saga, conn=db_conn, fields=["status"])
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=status_value(prior_saga_status),
        to_status=status_value(SagaStatus.COMPENSATED),
        conn=db_conn,
        trace_context=trace_context,
        event_type=AuditEngineEventType.SAGA_COMPENSATED,
    )
    await _notify_unreachable_steps_skipped(
        saga,
        reason="saga_compensated",
        db_conn=db_conn,
        trace_context=trace_context,
    )

    final_payload = SagaEventPayload(
        namespace=saga.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=None,
        status="SAGA_COMPENSATED",
        output={
            "completed_at": str(datetime.now(UTC)),
            "outcome": "STATE_RESTORED",
        },
    )
    await emit_saga_event(
        topic=TOPIC_ORCHESTRATOR_EVENTS,
        event_type=EventType.SAGA_COMPENSATED.value,
        payload_schema=final_payload,
        conn=db_conn,
    )
    from engine.child_sagas import on_child_saga_terminal

    await on_child_saga_terminal(saga, db_conn, trace_context=trace_context)


async def _emit_saga_failed_from_compensation(
    saga: SagaInstance,
    *,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
    reason: str,
    step_span_id: str | None = None,
    error_code: str | None = None,
    error_details: dict[str, Any] | None = None,
) -> None:
    prior_saga_status = saga.status
    saga.status = SagaStatus.FAILED
    await save_fields(saga, conn=db_conn, fields=["status"])
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=status_value(prior_saga_status),
        to_status=status_value(SagaStatus.FAILED),
        conn=db_conn,
        trace_context=trace_context,
        event_type=AuditEngineEventType.SAGA_FAILED,
        reason=reason,
    )
    await _notify_unreachable_steps_skipped(
        saga,
        reason="saga_failed",
        db_conn=db_conn,
        trace_context=trace_context,
    )

    output: dict[str, Any] = {
        "reason": reason,
        "failed_at": str(datetime.now(UTC)),
    }
    if step_span_id is not None:
        output["step_span_id"] = step_span_id
    if error_code is not None:
        output["error_code"] = error_code
    if error_details is not None:
        output["error_details"] = error_details

    failed_payload = SagaEventPayload(
        namespace=saga.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=None,
        status="SAGA_FAILED",
        output=output,
    )
    await emit_saga_event(
        topic=TOPIC_ORCHESTRATOR_EVENTS,
        event_type=EventType.SAGA_FAILED.value,
        payload_schema=failed_payload,
        conn=db_conn,
    )
    from engine.child_sagas import on_child_saga_terminal

    await on_child_saga_terminal(saga, db_conn, trace_context=trace_context)


async def _lock_next_compensation_candidate(
    saga: SagaInstance,
    at_or_below_seq: int,
    db_conn: BaseDBAsyncClient,
) -> SagaStepInstance | None:
    """Lock the highest forward row ``<= at_or_below_seq`` that needs undo work (one row).

    Rows without declared compensation or outside the undo window are filtered in SQL
    (``compensation_candidate_q``), and so are rows whose undo is settled (an undo row
    ``COMPENSATED``, or ``SKIPPED`` by an operator), so they are neither transferred nor locked: with
    ``ORDER BY forward_seq DESC LIMIT 1 FOR UPDATE`` Postgres locks only the returned row.
    Served by ``idx_saga_step_instances_forward_seq (saga_trace_id, forward_seq)``; the undo
    probes by ``idx_saga_step_instances_compensates_span_id``.

    The returned row carries ``undo_in_flight``: whether an undo row for it is still
    ``COMPENSATING``. Both undo probes are annotations on this same statement.
    """
    return (
        await SagaStepInstance.filter(
            compensation_candidate_q(),
            saga_trace_id=saga.trace_id,
            compensates_span_id__isnull=True,
            forward_seq__lte=at_or_below_seq,
        )
        .annotate(
            undo_done=_undo_row_exists(StepStatus.COMPENSATED, StepStatus.SKIPPED),
            undo_in_flight=_undo_row_exists(StepStatus.COMPENSATING),
        )
        .filter(undo_done=False)
        .using_db(db_conn)
        .select_for_update()
        .order_by("-forward_seq")
        .first()
    )


_STEP_TABLE = SagaStepInstance._meta.db_table


def _undo_row_exists(*statuses: StepStatus) -> RawSQL:
    """``EXISTS`` an undo row in one of ``statuses`` for the outer forward row (same saga).

    ``statuses`` are enum members, never user input. The outer query is the unaliased step
    table; the probe aliases it ``undo``.
    """
    accepted = ", ".join(f"'{status.value}'" for status in statuses)
    return RawSQL(
        f'EXISTS (SELECT 1 FROM "{_STEP_TABLE}" "undo" '
        f'WHERE "undo"."saga_trace_id" = "{_STEP_TABLE}"."saga_trace_id" '
        f'AND "undo"."compensates_span_id" = "{_STEP_TABLE}"."span_id" '
        f'AND "undo"."status" IN ({accepted}))'
    )


async def _hold_rollback(
    saga: SagaInstance,
    forward: SagaStepInstance,
    *,
    key: str,
    detail: dict[str, Any],
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
) -> None:
    """Stop the walk at ``forward`` and wait for an operator; its undo is not sent.

    ``key`` (see ``engine/undo_rows.py``) says what is wrong and is also the audit reason. The
    operator continues with ``start-compensation``: ``skip_undo``, or ``approve_undo`` when
    nothing but the approval is missing.
    """
    logger.warning(
        "Saga %s held for an operator: the undo of step %s was not sent (%s)",
        saga.trace_id,
        forward.span_id,
        key,
        extra={"saga_status": "AWAITING_RECOVERY", "step_span_id": forward.span_id},
    )
    forward.error_details = {**coerce_dict(forward.error_details), key: detail}
    await save_fields(forward, conn=db_conn, fields=["error_details"])
    prior_saga_status = saga.status
    saga.status = SagaStatus.AWAITING_RECOVERY
    await save_fields(saga, conn=db_conn, fields=["status"])
    await get_registry().engine.on_saga_transition(
        saga=saga,
        from_status=status_value(prior_saga_status),
        to_status=status_value(SagaStatus.AWAITING_RECOVERY),
        conn=db_conn,
        trace_context=trace_context,
        event_type=AuditEngineEventType.SAGA_AWAITING_RECOVERY,
        reason=key,
    )


async def _undo_policy_objection(
    saga: SagaInstance,
    forward: SagaStepInstance,
    comp_def: dict[str, Any],
    *,
    arguments: dict[str, Any],
    worker: tuple[str, str],
    tool_specs: list[dict[str, Any]],
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Run the undo step's own policy on the call about to be sent. None when it passes."""
    policy_name = str(comp_def.get("policy") or "").strip()
    if not policy_name:
        return None
    binding = _policy_binding(
        phase=POLICY_PHASE_BEFORE_COMMIT,
        saga=saga,
        step=forward,
        arguments=arguments,
        tool_specs=tool_specs,
    )
    # There is no undo row yet: it has the forward step's identity, but is a commit on its own
    # worker.
    binding["step"]["kind"] = "commit"
    binding["worker"] = {"name": worker[0], "version": worker[1]}
    gate = await run_policy_gate(
        policy_name=policy_name,
        phase=POLICY_PHASE_BEFORE_COMMIT,
        binding=binding,
        denial_code=ErrorCode.POLICY_COMMIT_DENIED.value,
        namespace=saga.namespace,
        saga_trace_id=saga.trace_id,
        step_span_id=forward.span_id,
        conn=db_conn,
        trace_context=trace_context,
        policy_definition=await load_policy_definition(
            comp_def.get("policy_artifact_id"), conn=db_conn
        ),
    )
    if gate.outcome == PolicyGateOutcome.PASSED:
        return None
    if gate.outcome == PolicyGateOutcome.DENIED:
        return {"reason": "policy_denied", "policy": policy_name}
    return {
        "reason": "policy_error",
        "policy": policy_name,
        "message": gate.error_message or "policy evaluation failed",
    }


async def _hold_gated_undo(
    saga: SagaInstance,
    forward: SagaStepInstance,
    comp_def: dict[str, Any],
    *,
    arguments: dict[str, Any],
    worker: tuple[str, str],
    tool_specs: list[dict[str, Any]],
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
) -> bool:
    """Hold the rollback if the undo step's policy or ``hitl`` asks for it. True when held.

    A refused undo waits for a person instead of failing: a rollback has nothing to fall back to.
    """
    objection = await _undo_policy_objection(
        saga,
        forward,
        comp_def,
        arguments=arguments,
        worker=worker,
        tool_specs=tool_specs,
        db_conn=db_conn,
        trace_context=trace_context,
    )
    if objection is None and comp_def.get("hitl"):
        objection = {"reason": "review"}
    if objection is None:
        return False
    await _hold_rollback(
        saga,
        forward,
        key=UNDO_NEEDS_APPROVAL,
        detail={**objection, "tool": _first_tool_name(tool_specs), "arguments": arguments},
        db_conn=db_conn,
        trace_context=trace_context,
    )
    return True


async def _schedule_compensation_for_forward(
    saga: SagaInstance,
    forward: SagaStepInstance,
    db_conn: BaseDBAsyncClient,
    *,
    trace_context: dict[str, Any] | None = None,
    approved: bool = False,
) -> None:
    """Send the undo of ``forward``, or hold the rollback for an operator.

    ``approved``: an operator has seen the call and wants it sent, so the undo step's policy and
    review no longer apply.
    """
    new_span = uuid.uuid4().hex[:16]
    cmd_idempotency_key = f"comp-{saga.trace_id}-{new_span}"

    schedule_acc = EngineTimingAccumulator()
    schedule_acc.start("comp_schedule")

    comp_def = undo_spec_from_forward(forward)
    with_spec = comp_def.get("with") or {}
    resolve_ctx = compensation_parameter_context(
        saga,
        forward,
        undo_span_id=new_span,
        idempotency_key=cmd_idempotency_key,
    )
    resolved_comp_input, missing = resolve_undo_arguments(comp_def, resolve_ctx)
    if missing:
        await _hold_rollback(
            saga,
            forward,
            key=UNDO_VALUES_MISSING,
            detail=missing,
            db_conn=db_conn,
            trace_context=trace_context,
        )
        return
    comp_worker, comp_worker_version = resolve_worker_from_compensation(
        comp_def,
        forward_worker=forward.worker,
        forward_worker_version=forward.worker_version,
    )
    comp_tool_specs, comp_resource_specs = compensation_tool_resource_specs(comp_def)
    if not approved and await _hold_gated_undo(
        saga,
        forward,
        comp_def,
        arguments=resolved_comp_input,
        worker=(comp_worker, comp_worker_version),
        tool_specs=comp_tool_specs,
        db_conn=db_conn,
        trace_context=trace_context,
    ):
        return
    undo_name, undo_version = undo_catalog_pin(forward, comp_def)
    undo_timeout = undo_timeout_seconds(comp_def, fallback=forward.timeout_seconds)
    undo_turns = undo_max_turns(comp_def)
    undo_input_ports = comp_def.get("inputs") if isinstance(comp_def.get("inputs"), dict) else {}

    try:
        command = DoCompensationCommand(
            type=CommandType.EXECUTE_COMPENSATION,
            namespace=saga.namespace,
            saga_trace_id=saga.trace_id,
            step_span_id=new_span,
            worker_name=comp_worker,
            worker_version=comp_worker_version,
            idempotency_key=cmd_idempotency_key,
            forward_step_span_id=forward.span_id,
            original_input=resolved_comp_input,
            failure_reason=failure_summary(forward),
            tool_specs=slim_tool_specs(comp_tool_specs),
            resource_specs=cast("list[ResourceSpec]", comp_resource_specs),
            worker_snapshot=worker_snapshot_for_compensation(comp_worker_version),
        )
    except ValidationError as exc:
        logger.error(
            "Cannot build the undo command for step %s (forward_seq=%s); saga %s fails: %s",
            forward.span_id,
            forward.forward_seq,
            saga.trace_id,
            exc,
        )
        forward_from_status = status_value(forward.status)
        forward.status = StepStatus.FAILED
        forward.error_code = ErrorCode.COMPENSATION_BUILD_ERROR
        forward.error_details = {"message": str(exc)}
        await save_fields(forward, conn=db_conn, fields=["status", "error_code", "error_details"])
        await get_registry().engine.on_step_transition(
            saga=saga,
            step=forward,
            from_status=forward_from_status,
            to_status=status_value(StepStatus.FAILED),
            conn=db_conn,
            trace_context=trace_context,
            event_type=AuditEngineEventType.STEP_FAILED,
            error_code=ErrorCode.COMPENSATION_BUILD_ERROR.value,
            reason="compensation_build_error",
        )
        await _emit_saga_failed_from_compensation(
            saga,
            db_conn=db_conn,
            trace_context=trace_context,
            reason="compensation_failed",
            step_span_id=forward.span_id,
            error_code=forward.error_code,
            error_details=forward.error_details,
        )
        return

    schedule_acc.stop("comp_schedule", bucket="schedule_ms")
    await emit_saga_event(
        topic=TOPIC_WORKER_COMMANDS,
        event_type=CommandType.EXECUTE_COMPENSATION.value,
        payload_schema=command,
        conn=db_conn,
    )
    logger.info(
        "Queued EXECUTE_COMPENSATION for step %s (forward_seq=%s)",
        forward.span_id,
        forward.forward_seq,
        extra={
            "command": "EXECUTE_COMPENSATION",
            "step_span_id": new_span,
            "forward_seq": forward.forward_seq,
        },
    )
    # The undo row is inserted with its dispatch timing (schedule buckets + perf_counter
    # anchor) already set: one INSERT, no follow-up UPDATE. Same order as forward dispatch
    # (``_emit_forward_command``): queue the command, write the row, then notify hooks.
    comp_step = await SagaStepInstance.create(
        span_id=new_span,
        compensates_span_id=forward.span_id,
        saga_trace_id=saga.trace_id,
        namespace=forward.namespace,
        saga=saga,
        step_id=forward.step_id,
        step_name=forward.step_name,
        order_index=forward.order_index,
        forward_seq=forward.forward_seq,
        loop_id=forward.loop_id,
        iteration=forward.iteration,
        idempotency_key=cmd_idempotency_key,
        timeout_seconds=undo_timeout,
        max_turns=undo_turns,
        status=StepStatus.COMPENSATING,
        worker=comp_worker,
        worker_version=comp_worker_version,
        step_kind="commit",
        step_definition_name=undo_name,
        step_definition_version=undo_version,
        input_ports=undo_input_ports,
        tools_allow=comp_tool_specs,
        tools_bind=[],
        resources_allow=comp_resource_specs,
        skills_allow=[],
        parameters_spec=with_spec if isinstance(with_spec, dict) else {},
        resolved_arguments=resolved_comp_input if isinstance(resolved_comp_input, dict) else {},
        prompt_ref=None,
        output_payload=None,
        error_details=None,
        compensation_definition=forward.compensation_definition,
        compensation_definition_name=undo_name,
        compensation_definition_version=undo_version,
        output_schema_ref=None,
        output_schema_artifact_id=None,
        policy_name=None,
        pending_review_payload=None,
        pending_engine_timing=merge_pending_engine(
            None,
            engine_add=schedule_acc.to_dict(),
            dispatch_anchor=time.perf_counter(),
        ),
        using_db=db_conn,
    )
    await get_registry().engine.on_step_created(
        saga=saga,
        step=comp_step,
        conn=db_conn,
        compensates_span_id=forward.span_id,
    )
    await get_registry().engine.on_compensation_scheduled(
        saga=saga,
        step=comp_step,
        conn=db_conn,
        trace_context=trace_context,
        forward=forward,
        compensation_span_id=new_span,
    )


def _log_compensation_skip(saga: SagaInstance, *, lowest_seq: int, highest_seq: int) -> None:
    """One line for forward rows the walk passed over without undo work."""
    if lowest_seq > highest_seq:
        return
    logger.info(
        "Saga %s compensation walk skipped forward_seq %s..%s "
        "(no compensation declared, no call was sent, or already undone).",
        saga.trace_id,
        lowest_seq,
        highest_seq,
    )


async def _dispatch_compensation_for_forward(
    saga: SagaInstance,
    forward: SagaStepInstance,
    db_conn: BaseDBAsyncClient,
    *,
    trace_context: dict[str, Any] | None,
) -> None:
    """Start undo work for ``forward`` (engine-native spawn wait, or a worker undo command)."""
    if forward.step_kind == "spawn_sagas":
        from engine.child_sagas import compensate_spawn_sagas_forward

        # Either parks (children still running) or marks the spawn compensated and
        # continues the LIFO walk itself.
        await compensate_spawn_sagas_forward(
            saga=saga,
            forward=forward,
            db_conn=db_conn,
            trace_context=trace_context,
        )
        return
    await _schedule_compensation_for_forward(
        saga,
        forward,
        db_conn,
        trace_context=trace_context,
    )


async def _advance_lifo_compensation(
    saga: SagaInstance,
    from_seq: int,
    db_conn: BaseDBAsyncClient,
    *,
    trace_context: dict[str, Any] | None = None,
) -> None:
    """Walk compensatable forward rows by ``forward_seq`` DESC starting at ``from_seq``.

    Each step asks the database for the next forward row that needs undo work, so rows
    without compensation, outside the undo window or already compensated cost nothing: they
    are not read into the engine and not locked. Only the row acted on is locked. When no candidate remains,
    the saga is COMPENSATED.
    """
    cursor = from_seq
    while cursor >= 0:
        forward = await _lock_next_compensation_candidate(saga, cursor, db_conn)
        if forward is None:
            break
        _log_compensation_skip(saga, lowest_seq=forward.forward_seq + 1, highest_seq=cursor)
        cursor = forward.forward_seq - 1

        # Defensive parity with the Python predicates (e.g. a JSON ``null`` compensation
        # block is NOT NULL in SQL but ``None`` once loaded).
        if not forward_needs_undo(forward):
            logger.info(
                "Saga %s skipping compensation for forward_seq %s (not compensatable).",
                saga.trace_id,
                forward.forward_seq,
            )
            continue

        # Annotation set by ``_lock_next_compensation_candidate`` (not a model field).
        if forward.undo_in_flight:  # pyright: ignore[reportAttributeAccessIssue]
            logger.warning(
                "Saga %s compensation already in flight for forward span %s.",
                saga.trace_id,
                forward.span_id,
            )
            return

        await _dispatch_compensation_for_forward(
            saga, forward, db_conn, trace_context=trace_context
        )
        return

    _log_compensation_skip(saga, lowest_seq=0, highest_seq=cursor)
    await _finalize_saga_compensated(saga, db_conn, trace_context=trace_context)


@trace_step()
async def send_approved_undo(
    saga: SagaInstance, forward: SagaStepInstance, *, db_conn: BaseDBAsyncClient
) -> None:
    """Send the undo the walk stopped at; the walk goes on when it succeeds."""
    await _schedule_compensation_for_forward(saga, forward, db_conn, approved=True)


async def trigger_compensation(
    saga: SagaInstance,
    *,
    forward_seq: int,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None = None,
):
    """Walk the LIFO compensation cursor from ``forward_seq`` and schedule or finalize.

    The forward row for each seq is left unchanged; undo work is recorded on child rows
    with ``compensates_span_id`` referencing that forward row's ``span_id``.
    """
    await _advance_lifo_compensation(
        saga,
        forward_seq,
        db_conn,
        trace_context=trace_context,
    )
