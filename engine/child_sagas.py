"""Engine-native spawn_sagas / join_sagas orchestration."""

from __future__ import annotations

import copy
import logging
import uuid
from typing import TYPE_CHECKING, Any

from common.catalog_errors import (
    CatalogDefinitionNotFoundError,
    InactiveCatalogDefinitionError,
)
from common.child_sagas import (
    CHILD_TERMINAL,
    build_child_resolve_context,
    child_start_idempotency_key,
    jsonpath_first,
    resolve_items_from_context,
    summarize_join_children,
    validate_spawn_items,
)
from common.config import get_settings
from common.contracts import StepFailedEvent
from common.loops import parse_executable_step
from common.models import (
    EventType,
    SagaChild,
    SagaInstance,
    SagaStatus,
    SagaStepInstance,
    StepStatus,
)
from common.schemas.saga import JoinSagasStep, SpawnSagasStep, SpawnSpec
from common.step_output import wrap_step_output_data
from common.utils import status_value
from tortoise.transactions import in_transaction

from engine.api.saga_start import (
    _create_saga_and_steps,
    _hydrate_definition,
    _require_saga_definition,
    _resolve_idempotent_starts,
)
from engine.saga_rows import load_saga_fields, lock_saga
from engine.step_writes import save_fields
from engine.utils import resolve_parameters_spec

if TYPE_CHECKING:
    from tortoise.backends.base.client import BaseDBAsyncClient

logger = logging.getLogger(__name__)


def frozen_step_spec(saga: SagaInstance, step_id: str) -> dict[str, Any] | None:
    """Return the frozen blueprint mapping for ``step_id`` (top-level only).

    ``saga`` must carry ``frozen_steps``: a locked saga does not until
    ``load_saga_fields(saga, "frozen_steps", …)`` (see ``engine.saga_rows``).
    """
    for raw in saga.frozen_steps or []:
        if isinstance(raw, dict) and raw.get("id") == step_id:
            return dict(raw)
    return None


def parse_spawn_step(saga: SagaInstance, step_id: str) -> SpawnSagasStep:
    raw = frozen_step_spec(saga, step_id)
    if raw is None:
        raise ValueError(f"spawn step {step_id!r} not found in frozen_steps")
    parsed = parse_executable_step(raw)
    if not isinstance(parsed, SpawnSagasStep):
        raise ValueError(f"step {step_id!r} is not kind spawn_sagas")
    return parsed


def parse_join_step(saga: SagaInstance, step_id: str) -> JoinSagasStep:
    raw = frozen_step_spec(saga, step_id)
    if raw is None:
        raise ValueError(f"join step {step_id!r} not found in frozen_steps")
    parsed = parse_executable_step(raw)
    if not isinstance(parsed, JoinSagasStep):
        raise ValueError(f"step {step_id!r} is not kind join_sagas")
    return parsed


def _spawn_validation_error_code(message: str) -> str:
    for known in (
        "SPAWN_EMPTY_ITEMS",
        "TOO_MANY_CHILDREN",
        "SPAWN_ITEM_MISSING_ID",
        "SPAWN_RESULT_FROM_REQUIRED",
    ):
        if known in message:
            return known
    return "SPAWN_VALIDATION_ERROR"


async def _fail_spawn_step(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    code: str,
    message: str,
    db_conn: BaseDBAsyncClient,
) -> None:
    from engine.logic import _apply_step_failure_lifecycle

    synthetic = StepFailedEvent(
        saga_trace_id=saga.trace_id,
        namespace=saga.namespace,
        event_type=EventType.STEP_FAILED.value,
        step_span_id=step.span_id,
        error_details={"code": code, "message": message},
    )
    await _apply_step_failure_lifecycle(saga, step, synthetic, db_conn)


async def _spawn_children(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    spec: SpawnSpec,
    validated: list[tuple[str, dict[str, Any]]],
    db_conn: BaseDBAsyncClient,
) -> list[dict[str, str]]:
    """Create (or reuse) one child saga + link row per item; ``{item_id, child_trace_id}`` each.

    Data shared by every child is read once per spawn, not once per child: the child
    definition, existing children for the items' start keys, existing link rows, and the
    hydrated child blueprint (hydrated lazily — only when a child is actually created — and
    deep-copied per child). Idempotent: re-running a spawn reuses existing children and links;
    a repeated item id reuses the child created for its first occurrence.
    """
    settings = get_settings()
    definition = await _require_saga_definition(
        namespace=saga.namespace,
        name=spec.saga_name,
        version=spec.saga_version,
        conn=db_conn,
    )
    key_for_item = {
        item_id: child_start_idempotency_key(saga.trace_id, step.step_id, item_id)
        for item_id, _ in validated
    }
    keys = list(dict.fromkeys(key_for_item.values()))
    child_for_key = await _resolve_idempotent_starts(
        namespace=saga.namespace,
        definition_id=str(definition.id),
        idempotency_keys=keys,
        conn=db_conn,
    )
    linked: set[str] = {
        str(key)
        for key in await SagaChild.filter(idempotency_key__in=keys)
        .using_db(db_conn)
        .values_list("idempotency_key", flat=True)
    }
    input_map = {
        key: entry.model_dump(by_alias=True, exclude_none=True) for key, entry in spec.input.items()
    }
    frozen_steps: list[dict[str, Any]] | None = None

    children: list[dict[str, str]] = []
    for item_id, item in validated:
        idem_key = key_for_item[item_id]
        child_trace_id = child_for_key.get(idem_key)
        if child_trace_id is None:
            if frozen_steps is None:
                frozen_steps = await _hydrate_definition(
                    definition=definition,
                    namespace=saga.namespace,
                    name=spec.saga_name,
                    version=spec.saga_version,
                    schemas_root=settings.schemas_root,
                    compensations_root=settings.compensations_root,
                    policies_root=settings.policies_root,
                    prompts_root=settings.prompts_root,
                    skills_root=settings.skills_root,
                )
            resolve_ctx = build_child_resolve_context(
                saga.context or {},
                item,
                item_var=spec.item_var,
            )
            child_trace_id = await _create_saga_and_steps(
                conn=db_conn,
                definition=definition,
                namespace=saga.namespace,
                name=spec.saga_name,
                version=spec.saga_version,
                input=resolve_parameters_spec(input_map, resolve_ctx),
                idempotency_key=idem_key,
                schemas_root=settings.schemas_root,
                compensations_root=settings.compensations_root,
                policies_root=settings.policies_root,
                prompts_root=settings.prompts_root,
                skills_root=settings.skills_root,
                parent_trace_id=saga.trace_id,
                frozen_steps=copy.deepcopy(frozen_steps),
            )
            child_for_key[idem_key] = child_trace_id
        if idem_key not in linked:
            await SagaChild.create(
                id=uuid.uuid4(),
                namespace=saga.namespace,
                parent_trace_id=saga.trace_id,
                spawn_step_id=step.step_id,
                spawn_span_id=step.span_id,
                item_id=item_id,
                child_trace_id=child_trace_id,
                idempotency_key=idem_key,
                using_db=db_conn,
            )
            linked.add(idem_key)
        children.append({"item_id": item_id, "child_trace_id": child_trace_id})
    return children


async def execute_spawn_sagas(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None = None,
) -> None:
    """Create child sagas for each item and complete the spawn step.

    Child creates run in a nested transaction (savepoint). Hydrate / catalog
    failures after some children were written roll that savepoint back before the
    spawn step is marked failed on ``db_conn``, so the outer schedule transaction
    never commits orphan children alongside a failed spawn.
    """
    from engine.logic import _finalize_step_output_and_advance

    await load_saga_fields(saga, "frozen_steps", conn=db_conn)
    try:
        spawn_model = parse_spawn_step(saga, step.step_id)
        spec = spawn_model.spawn
        items = resolve_items_from_context(spec.items_from, saga.context or {})
        validated = validate_spawn_items(items, max_children=spec.max_children)
    except ValueError as exc:
        msg = str(exc)
        await _fail_spawn_step(
            saga=saga,
            step=step,
            code=_spawn_validation_error_code(msg),
            message=msg,
            db_conn=db_conn,
        )
        return

    try:
        # Nested txn → SAVEPOINT when the caller already holds ``db_conn`` in a
        # transaction (schedule / ingest). Rollback on error drops partial children.
        async with in_transaction() as spawn_conn:
            children_out = await _spawn_children(
                saga=saga,
                step=step,
                spec=spec,
                validated=validated,
                db_conn=spawn_conn,
            )
    except InactiveCatalogDefinitionError as exc:
        await _fail_spawn_step(
            saga=saga,
            step=step,
            code=(
                "SPAWN_CHILD_DEFINITION_INACTIVE"
                if exc.kind == "saga"
                else "SPAWN_CHILD_HYDRATE_FAILED"
            ),
            message=str(exc),
            db_conn=db_conn,
        )
        return
    except CatalogDefinitionNotFoundError as exc:
        await _fail_spawn_step(
            saga=saga,
            step=step,
            code=(
                "SPAWN_CHILD_DEFINITION_NOT_FOUND"
                if exc.kind == "saga"
                else "SPAWN_CHILD_HYDRATE_FAILED"
            ),
            message=str(exc),
            db_conn=db_conn,
        )
        return
    except ValueError as exc:
        await _fail_spawn_step(
            saga=saga,
            step=step,
            code="SPAWN_CHILD_HYDRATE_FAILED",
            message=str(exc),
            db_conn=db_conn,
        )
        return

    await _finalize_step_output_and_advance(
        saga,
        step,
        wrap_step_output_data({"spawned": len(children_out), "children": children_out}),
        db_conn,
        trace_context=trace_context,
    )


async def _spawn_links(
    *,
    parent_trace_id: str,
    spawn_step_id: str,
    namespace: str,
    db_conn: BaseDBAsyncClient,
) -> list[SagaChild]:
    """Link rows of one spawn step, in spawn order (one read)."""
    return (
        await SagaChild.filter(
            namespace=namespace,
            parent_trace_id=parent_trace_id,
            spawn_step_id=spawn_step_id,
        )
        .using_db(db_conn)
        .order_by("created_at")
        .all()
    )


async def _child_statuses(links: list[SagaChild], db_conn: BaseDBAsyncClient) -> dict[str, str]:
    """``child_trace_id`` → status of the linked children that exist (one read, two columns)."""
    if not links:
        return {}
    rows = (
        await SagaInstance.filter(trace_id__in=list({link.child_trace_id for link in links}))
        .using_db(db_conn)
        .values_list("trace_id", "status")
    )
    return {str(trace_id): status_value(status) for trace_id, status in rows}


def _all_children_terminal(statuses: dict[str, str]) -> bool:
    return bool(statuses) and all(status in CHILD_TERMINAL for status in statuses.values())


async def _child_contexts(trace_ids: list[str], db_conn: BaseDBAsyncClient) -> dict[str, Any]:
    """``trace_id`` → saga context for ``trace_ids`` (one read)."""
    if not trace_ids:
        return {}
    rows = (
        await SagaInstance.filter(trace_id__in=trace_ids)
        .using_db(db_conn)
        .values_list("trace_id", "context")
    )
    return {str(trace_id): context for trace_id, context in rows}


async def _child_failure_details(
    trace_ids: list[str], db_conn: BaseDBAsyncClient
) -> dict[str, Any]:
    """``trace_id`` → ``error_details`` of each child's latest FAILED / TIMED_OUT forward step.

    Loads all matching children in one query, ordered per saga by ``forward_seq`` DESC so the
    first row seen for a saga is its latest failure.
    """
    if not trace_ids:
        return {}
    rows = (
        await SagaStepInstance.filter(
            saga_trace_id__in=trace_ids,
            compensates_span_id__isnull=True,
            status__in=[StepStatus.FAILED, StepStatus.TIMED_OUT],
        )
        .using_db(db_conn)
        .order_by("saga_trace_id", "-forward_seq")
        .values_list("saga_trace_id", "error_details")
    )
    latest: dict[str, Any] = {}
    for trace_id, details in rows:
        latest.setdefault(str(trace_id), details)
    return latest


def _child_error(status: str, details: Any) -> dict[str, Any]:
    if isinstance(details, dict):
        return dict(details)
    return {"code": status, "message": f"Child saga ended with status {status}"}


def _join_entry(
    link: SagaChild,
    *,
    statuses: dict[str, str],
    contexts: dict[str, Any],
    failures: dict[str, Any],
    result_from: str,
) -> dict[str, Any]:
    trace_id = link.child_trace_id
    status = statuses.get(trace_id)
    entry: dict[str, Any] = {"item_id": link.item_id, "child_trace_id": trace_id}
    if status is None:
        return {
            **entry,
            "status": SagaStatus.FAILED.value,
            "output": None,
            "error": {"code": "CHILD_MISSING", "message": f"Child saga {trace_id} not found"},
        }
    if status == SagaStatus.COMPLETED.value:
        output = jsonpath_first(contexts.get(trace_id) or {}, result_from)
        return {**entry, "status": status, "output": output, "error": None}
    error = _child_error(status, failures.get(trace_id))
    return {**entry, "status": status, "output": None, "error": error}


async def build_join_payload(
    *,
    parent: SagaInstance,
    join_step: SagaStepInstance,
    db_conn: BaseDBAsyncClient,
    links: list[SagaChild] | None = None,
    statuses: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Assemble join output data from linked children (wait_all assumption).

    A constant number of reads whatever the child count: links and statuses (skipped when the
    caller already loaded them), the contexts of completed children, and the failure details
    of the others. ``context`` is read only for completed children (``result_from``).
    """
    await load_saga_fields(parent, "frozen_steps", conn=db_conn)
    join_model = parse_join_step(parent, join_step.step_id)
    spawn_step_id = join_model.join.spawn_step_id
    result_from = parse_spawn_step(parent, spawn_step_id).spawn.result_from
    if links is None:
        links = await _spawn_links(
            parent_trace_id=parent.trace_id,
            spawn_step_id=spawn_step_id,
            namespace=parent.namespace,
            db_conn=db_conn,
        )
    if statuses is None:
        statuses = await _child_statuses(links, db_conn)
    completed = [t for t, status in statuses.items() if status == SagaStatus.COMPLETED.value]
    unsuccessful = [t for t, status in statuses.items() if status != SagaStatus.COMPLETED.value]
    contexts = await _child_contexts(completed, db_conn)
    failures = await _child_failure_details(unsuccessful, db_conn)

    children_payload = [
        _join_entry(
            link,
            statuses=statuses,
            contexts=contexts,
            failures=failures,
            result_from=result_from,
        )
        for link in links
    ]
    summary = summarize_join_children([{"status": e["status"]} for e in children_payload])
    return {"summary": summary, "children": children_payload}


async def load_spawn_child_statuses(
    *,
    parent_trace_id: str,
    spawn_step_id: str,
    namespace: str,
    db_conn: BaseDBAsyncClient,
) -> dict[str, str]:
    """``child_trace_id`` → status for the children of a spawn step (two small reads)."""
    links = await _spawn_links(
        parent_trace_id=parent_trace_id,
        spawn_step_id=spawn_step_id,
        namespace=namespace,
        db_conn=db_conn,
    )
    return await _child_statuses(links, db_conn)


async def try_complete_join(
    *,
    parent: SagaInstance,
    join_step: SagaStepInstance,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None = None,
) -> bool:
    """Complete join when all children are terminal. Returns True if completed/failed."""
    from engine.logic import _apply_step_failure_lifecycle, _finalize_step_output_and_advance

    if join_step.status != StepStatus.IN_PROGRESS:
        return False

    await load_saga_fields(parent, "frozen_steps", conn=db_conn)
    join_model = parse_join_step(parent, join_step.step_id)
    links = await _spawn_links(
        parent_trace_id=parent.trace_id,
        spawn_step_id=join_model.join.spawn_step_id,
        namespace=parent.namespace,
        db_conn=db_conn,
    )
    statuses = await _child_statuses(links, db_conn)
    if not _all_children_terminal(statuses):
        return False

    # Terminal child statuses are final, so the statuses just read stay valid for the payload.
    payload = await build_join_payload(
        parent=parent,
        join_step=join_step,
        db_conn=db_conn,
        links=links,
        statuses=statuses,
    )
    summary = payload.get("summary") or {}
    if not join_model.join.allow_zero_success and int(summary.get("succeeded") or 0) == 0:
        synthetic = StepFailedEvent(
            saga_trace_id=parent.trace_id,
            namespace=parent.namespace,
            event_type=EventType.STEP_FAILED.value,
            step_span_id=join_step.span_id,
            error_details={
                "code": "ALL_CHILDREN_FAILED",
                "message": "join_sagas: no children completed successfully",
                "summary": summary,
            },
        )
        await _apply_step_failure_lifecycle(parent, join_step, synthetic, db_conn)
        return True

    await _finalize_step_output_and_advance(
        parent,
        join_step,
        wrap_step_output_data(payload),
        db_conn,
        trace_context=trace_context,
    )
    return True


async def park_or_complete_join(
    *,
    saga: SagaInstance,
    step: SagaStepInstance,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None = None,
) -> None:
    """Join entrypoint from trigger_step: park IN_PROGRESS or complete immediately."""
    completed = await try_complete_join(
        parent=saga,
        join_step=step,
        db_conn=db_conn,
        trace_context=trace_context,
    )
    if completed:
        logger.info(
            "join_sagas %s completed immediately for saga %s",
            step.step_id,
            saga.trace_id,
        )
    else:
        logger.info(
            "join_sagas %s parked (waiting on children) for saga %s",
            step.step_id,
            saga.trace_id,
        )


async def on_child_saga_terminal(
    child: SagaInstance,
    db_conn: BaseDBAsyncClient,
    *,
    trace_context: dict[str, Any] | None = None,
) -> None:
    """Wake parent join and/or resume spawn compensation after a child terminals."""
    parent_trace_id = child.parent_trace_id
    if not parent_trace_id:
        return

    parent = await lock_saga(parent_trace_id, conn=db_conn)
    if parent is None:
        return

    join_step = (
        await SagaStepInstance.filter(
            saga_trace_id=parent.trace_id,
            step_kind="join_sagas",
            status=StepStatus.IN_PROGRESS,
            compensates_span_id__isnull=True,
        )
        .using_db(db_conn)
        .select_for_update()
        .first()
    )
    if join_step is not None:
        await try_complete_join(
            parent=parent,
            join_step=join_step,
            db_conn=db_conn,
            trace_context=trace_context,
        )

    if parent.status == SagaStatus.COMPENSATING:
        await maybe_resume_spawn_compensation(
            parent=parent,
            db_conn=db_conn,
            trace_context=trace_context,
        )


async def children_all_terminal_for_spawn(
    *,
    parent: SagaInstance,
    spawn_step_id: str,
    db_conn: BaseDBAsyncClient,
) -> bool:
    statuses = await load_spawn_child_statuses(
        parent_trace_id=parent.trace_id,
        spawn_step_id=spawn_step_id,
        namespace=parent.namespace,
        db_conn=db_conn,
    )
    return _all_children_terminal(statuses)


_SPAWN_UNDO_OUTPUT = {"data": {"awaited_children": True}}


async def _create_spawn_undo_row(
    saga: SagaInstance,
    forward: SagaStepInstance,
    *,
    status: StepStatus,
    db_conn: BaseDBAsyncClient,
) -> SagaStepInstance:
    """Engine-side undo row for a spawn step (no worker command).

    ``COMPENSATING``: the LIFO walk is parked on this spawn until its children are terminal
    (the walk treats it like an in-flight worker undo; ``maybe_resume_spawn_compensation``
    resumes it). ``COMPENSATED``: the children were already terminal.
    """
    return await SagaStepInstance.create(
        span_id=uuid.uuid4().hex[:16],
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
        idempotency_key=f"{forward.idempotency_key}:spawn-compensate",
        timeout_seconds=forward.timeout_seconds,
        max_turns=forward.max_turns,
        status=status,
        worker=forward.worker,
        worker_version=forward.worker_version,
        step_kind=forward.step_kind,
        tools_allow=[],
        resources_allow=[],
        parameters_spec={},
        resolved_arguments={},
        prompt_ref=None,
        output_payload=_SPAWN_UNDO_OUTPUT if status == StepStatus.COMPENSATED else None,
        error_details=None,
        compensation_definition=None,
        output_schema=None,
        policy_name=None,
        pending_review_payload=None,
        using_db=db_conn,
    )


async def compensate_spawn_sagas_forward(
    *,
    saga: SagaInstance,
    forward: SagaStepInstance,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None = None,
) -> bool:
    """Engine-native spawn compensation, reached by the LIFO walk (``forward`` has no undo row).

    Children all terminal: record the spawn as compensated and continue the walk; returns True.
    Otherwise record the wait as an in-flight (``COMPENSATING``) undo row and park; returns
    False. The parked row is what ``maybe_resume_spawn_compensation`` resumes when a child
    finishes — the walk's position is recorded, not inferred.
    """
    from engine.logic import _advance_lifo_compensation

    terminal = await children_all_terminal_for_spawn(
        parent=saga,
        spawn_step_id=forward.step_id,
        db_conn=db_conn,
    )
    await _create_spawn_undo_row(
        saga,
        forward,
        status=StepStatus.COMPENSATED if terminal else StepStatus.COMPENSATING,
        db_conn=db_conn,
    )
    if not terminal:
        logger.info(
            "Saga %s spawn compensation parked waiting for children of %s",
            saga.trace_id,
            forward.step_id,
        )
        return False

    await _advance_lifo_compensation(
        saga,
        forward.forward_seq - 1,
        db_conn,
        trace_context=trace_context,
    )
    return True


async def maybe_resume_spawn_compensation(
    *,
    parent: SagaInstance,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None = None,
) -> None:
    """If ``parent``'s LIFO walk is parked on a spawn whose children are now all terminal,
    mark that spawn compensated and continue the walk.

    The walk runs one undo at a time, so at most one undo row is in flight (``COMPENSATING``):
    a spawn wait → resume it once its children are terminal; a worker undo → nothing to do
    here (its ``STEP_COMPENSATED`` continues the walk). Only that recorded position is ever
    resumed — never "the latest spawn", which let a walk parked on an earlier spawn hang.
    """
    if parent.status != SagaStatus.COMPENSATING:
        return
    in_flight = (
        await SagaStepInstance.filter(
            saga_trace_id=parent.trace_id,
            compensates_span_id__isnull=False,
            status=StepStatus.COMPENSATING,
        )
        .using_db(db_conn)
        .select_for_update()
        .order_by("-forward_seq")
        .first()
    )
    if in_flight is None:
        await _resume_legacy_spawn_wait(parent=parent, db_conn=db_conn, trace_context=trace_context)
        return
    if in_flight.step_kind != "spawn_sagas":
        return
    if not await children_all_terminal_for_spawn(
        parent=parent,
        spawn_step_id=in_flight.step_id,
        db_conn=db_conn,
    ):
        return

    from engine.logic import _advance_lifo_compensation

    in_flight.status = StepStatus.COMPENSATED
    in_flight.output_payload = _SPAWN_UNDO_OUTPUT
    await save_fields(in_flight, conn=db_conn, fields=["status", "output_payload"])
    await _advance_lifo_compensation(
        parent,
        in_flight.forward_seq - 1,
        db_conn,
        trace_context=trace_context,
    )


async def _resume_legacy_spawn_wait(
    *,
    parent: SagaInstance,
    db_conn: BaseDBAsyncClient,
    trace_context: dict[str, Any] | None,
) -> None:
    """Sagas parked on a spawn before parks were recorded as undo rows (nothing in flight).

    Previous behaviour: resume the latest spawn step unless it is already compensated. Going
    through ``compensate_spawn_sagas_forward`` records the wait from here on if the children
    are still running.
    """
    spawn_forward = (
        await SagaStepInstance.filter(
            saga_trace_id=parent.trace_id,
            step_kind="spawn_sagas",
            compensates_span_id__isnull=True,
            status__in=[
                StepStatus.COMPLETED,
                StepStatus.FAILED,
                StepStatus.TIMED_OUT,
                StepStatus.IN_PROGRESS,
            ],
        )
        .using_db(db_conn)
        .order_by("-forward_seq")
        .first()
    )
    if spawn_forward is None:
        return
    already = (
        await SagaStepInstance.filter(
            saga_trace_id=parent.trace_id,
            compensates_span_id=spawn_forward.span_id,
            status=StepStatus.COMPENSATED,
        )
        .using_db(db_conn)
        .exists()
    )
    if already:
        return
    await compensate_spawn_sagas_forward(
        saga=parent,
        forward=spawn_forward,
        db_conn=db_conn,
        trace_context=trace_context,
    )
