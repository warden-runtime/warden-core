"""
Start-saga handler: creates a saga instance and steps from a definition, then emits
SAGA_STARTED so the engine consumer runs the state machine. All in one transaction.
"""

import logging
import uuid
from collections.abc import Iterable
from typing import Any, NamedTuple

from common.config import get_settings
from common.contracts import SagaEventPayload
from common.loops import (
    build_loop_definitions,
    initial_loops_context,
    take_initial_materialization_segment,
)
from common.models import (
    EventType,
    SagaDefinition,
    SagaInstance,
    SagaStatus,
)
from common.outbox import emit_saga_event
from common.plugins.registry import get_registry
from common.topics import TOPIC_ORCHESTRATOR_EVENTS
from tortoise.backends.base.client import BaseDBAsyncClient
from tortoise.transactions import in_transaction

from engine.api.saga_errors import (
    DefinitionNotFoundError,
    InactiveSagaDefinitionError,
    StartIdempotencyConflictError,
)
from engine.saga_hydrate import hydrate_authoring_body_to_frozen_steps
from engine.step_materialize import materialize_executable_steps

logger = logging.getLogger(__name__)

_DEFINITION_NOT_FOUND = (
    "SagaDefinition not found: namespace={namespace!r}, name={name!r}, version={version!r}"
)


class StartSagaResult(NamedTuple):
    trace_id: str
    created: bool


def _executable_shell_ids(frozen_steps: list[Any]) -> list[str]:
    """All reason/commit step ids in the frozen blueprint (including loop bodies)."""
    ids: list[str] = []
    for raw in frozen_steps:
        if not isinstance(raw, dict):
            continue
        if raw.get("kind") == "loop":
            for body in raw.get("steps") or []:
                if isinstance(body, dict) and body.get("id"):
                    ids.append(str(body["id"]))
        elif raw.get("id"):
            ids.append(str(raw["id"]))
    return ids


async def _resolve_idempotent_starts(
    *,
    namespace: str,
    definition_id: str,
    idempotency_keys: Iterable[str],
    conn: BaseDBAsyncClient | None = None,
) -> dict[str, str]:
    """Existing trace_id per start key already used for this definition (one query).

    Raises ``StartIdempotencyConflictError`` for a key used in ``namespace`` only by *another*
    definition. A key used by this definition resolves to its saga even if another definition
    also used it (legacy rows from before per-definition key scoping). Served by
    ``idx_saga_instances_namespace_start_idempotency_key`` (migration 018).
    """
    keys = list(dict.fromkeys(idempotency_keys))
    if not keys:
        return {}
    q = SagaInstance.filter(namespace=namespace, start_idempotency_key__in=keys)
    if conn is not None:
        q = q.using_db(conn)
    rows = await q.values_list("start_idempotency_key", "definition_id", "trace_id")

    same: dict[str, str] = {}
    other: dict[str, str] = {}
    for key, row_definition_id, trace_id in rows:
        if row_definition_id == definition_id:
            same.setdefault(key, trace_id)
        else:
            other.setdefault(key, row_definition_id)
    for key in keys:
        if key in same:
            logger.info(
                "Idempotent start: returning existing saga %s for key %s (definition %s)",
                same[key],
                key,
                definition_id,
            )
        elif key in other:
            raise StartIdempotencyConflictError(
                namespace=namespace,
                idempotency_key=key,
                existing_definition_id=other[key],
            )
    return same


async def _resolve_idempotent_start(
    *,
    namespace: str,
    definition_id: str,
    idempotency_key: str | None,
    conn: BaseDBAsyncClient | None = None,
) -> str | None:
    """Return an existing trace_id for this definition+key, or raise on cross-definition reuse."""
    if idempotency_key is None:
        return None
    found = await _resolve_idempotent_starts(
        namespace=namespace,
        definition_id=definition_id,
        idempotency_keys=[idempotency_key],
        conn=conn,
    )
    return found.get(idempotency_key)


async def _require_saga_definition(
    *,
    namespace: str,
    name: str,
    version: str,
    conn: BaseDBAsyncClient | None = None,
) -> SagaDefinition:
    q = SagaDefinition.filter(namespace=namespace, name=name, version=version)
    if conn is not None:
        q = q.using_db(conn)
    definition = await q.first()
    if definition is None:
        raise DefinitionNotFoundError(namespace=namespace, name=name, version=version)
    if not definition.is_active:
        raise InactiveSagaDefinitionError(namespace=namespace, name=name, version=version)
    return definition


async def _hydrate_definition(
    *,
    definition: SagaDefinition,
    namespace: str,
    name: str,
    version: str,
    schemas_root: str | None,
    compensations_root: str | None,
    policies_root: str | None = None,
    prompts_root: str | None = None,
    skills_root: str | None = None,
) -> list[dict[str, Any]]:
    """Executable ``frozen_steps`` for ``definition`` (catalog refs resolved, assets frozen).

    Depends only on the definition and the asset roots — not on the start input — so one
    result can seed several instances (child spawn hydrates once per spawn).
    """
    if not isinstance(definition.body, dict):
        raise ValueError(
            f"Saga definition {name!r}@{version} body must be a mapping (authoring AST)"
        )
    return await hydrate_authoring_body_to_frozen_steps(
        body=definition.body,
        namespace=namespace,
        name=name,
        version=version,
        description=str(definition.body.get("description") or ""),
        compensations_root=compensations_root,
        policies_root=policies_root,
        schemas_root=schemas_root,
        prompts_root=prompts_root,
        skills_root=skills_root,
    )


async def _create_saga_and_steps(
    *,
    conn: BaseDBAsyncClient,
    definition: SagaDefinition,
    namespace: str,
    name: str,
    version: str,
    input: dict[str, Any],
    idempotency_key: str | None,
    schemas_root: str | None,
    compensations_root: str | None,
    policies_root: str | None = None,
    prompts_root: str | None = None,
    skills_root: str | None = None,
    parent_trace_id: str | None = None,
    frozen_steps: list[dict[str, Any]] | None = None,
) -> str:
    """Create the instance, its first materialization segment and SAGA_STARTED.

    ``frozen_steps``: a blueprint already produced by ``_hydrate_definition`` for this
    definition (owned by this call — pass a copy when reusing one); hydrated here when None.
    """
    if frozen_steps is None:
        frozen_steps = await _hydrate_definition(
            definition=definition,
            namespace=namespace,
            name=name,
            version=version,
            schemas_root=schemas_root,
            compensations_root=compensations_root,
            policies_root=policies_root,
            prompts_root=prompts_root,
            skills_root=skills_root,
        )
    segment, loop_state = take_initial_materialization_segment(frozen_steps)
    loop_definitions = build_loop_definitions(frozen_steps)

    trace_id = uuid.uuid4().hex
    step_shells = {
        step_id: {"output": {"data": {}}, "facts": {}}
        for step_id in _executable_shell_ids(frozen_steps)
    }
    context: dict[str, Any] = {
        "input": input or {},
        "steps": step_shells,
        "loops": initial_loops_context(frozen_steps),
    }
    saga = await SagaInstance.create(
        trace_id=trace_id,
        namespace=namespace,
        definition_id=str(definition.id),
        definition_name=definition.name,
        definition_version=definition.version,
        status=SagaStatus.PENDING,
        context=context,
        frozen_steps=frozen_steps,
        loop_definitions=loop_definitions,
        loop_state=loop_state,
        start_idempotency_key=idempotency_key,
        parent_trace_id=parent_trace_id,
        using_db=conn,
    )
    await get_registry().engine.on_saga_created(
        saga=saga,
        conn=conn,
        definition_id=str(definition.id),
        definition_name=definition.name,
        definition_version=definition.version,
        step_count=len(segment),
    )
    await materialize_executable_steps(
        saga=saga,
        step_specs=segment,
        start_forward_seq=0,
        start_order_index=0,
        conn=conn,
    )

    payload = SagaEventPayload(
        namespace=namespace,
        saga_trace_id=trace_id,
        step_span_id=None,
        status="PENDING",
        output={},
    )
    await emit_saga_event(
        topic=TOPIC_ORCHESTRATOR_EVENTS,
        event_type=EventType.SAGA_STARTED.value,
        payload_schema=payload,
        conn=conn,
    )
    return trace_id


async def start_saga(
    *,
    namespace: str,
    name: str,
    version: str,
    input: dict[str, Any],
    idempotency_key: str | None = None,
) -> StartSagaResult:
    """Create saga and step instances from definition, emit SAGA_STARTED in one transaction.

    When idempotency_key is provided, if a saga was already started with that key for
    the same definition (namespace, name, version), returns its trace_id without
    creating a new saga. Reusing a key for a different definition raises
    StartIdempotencyConflictError.

    Delay-tail materialization: only the prefix through the first loop's iteration-1
    body (or the full linear blueprint when there is no loop) is created at start.

    The definition and idempotency lookups run once, inside the transaction (an idempotent
    replay costs two indexed reads and no writes).
    """
    settings = get_settings()

    async with in_transaction() as conn:
        definition = await _require_saga_definition(
            namespace=namespace,
            name=name,
            version=version,
            conn=conn,
        )
        definition_id = str(definition.id)

        existing_trace_id = await _resolve_idempotent_start(
            namespace=namespace,
            definition_id=definition_id,
            idempotency_key=idempotency_key,
            conn=conn,
        )
        if existing_trace_id is not None:
            return StartSagaResult(existing_trace_id, created=False)

        trace_id = await _create_saga_and_steps(
            conn=conn,
            definition=definition,
            namespace=namespace,
            name=name,
            version=version,
            input=input,
            idempotency_key=idempotency_key,
            schemas_root=settings.schemas_root,
            compensations_root=settings.compensations_root,
            policies_root=settings.policies_root,
            prompts_root=settings.prompts_root,
            skills_root=settings.skills_root,
        )

    logger.info("Started saga %s (namespace=%s, definition=%s)", trace_id, namespace, name)
    return StartSagaResult(trace_id, created=True)
