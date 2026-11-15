"""Saga row reads for engine transitions: lock the runtime state, load the blueprint on demand.

``frozen_steps`` (hydrated blueprint: prompts, skills, policy, schemas) and
``loop_definitions`` (loop body specs) are written once at saga start and never change.
Only loop boundaries (``engine.loop_control``) and child-saga spawn / join
(``engine.child_sagas``) need them.

:func:`lock_saga` therefore selects :data:`SAGA_STATE_FIELDS` only. Callers that need a
blueprint column load it with :func:`load_saga_fields` first. The locked instance is a
*partial* model:

* reading a blueprint attribute before loading it raises ``AttributeError`` (no silent
  ``None``), including in registry hooks that receive the saga;
* it cannot be saved without ``update_fields`` (``IncompleteInstanceError``) — engine code
  always names columns via ``engine.step_writes.save_fields``.

Loop boundaries need one loop's definition, not the whole column: :func:`load_loop_definition`
reads just that key (``loop_definitions -> $loop_id``).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from common.models import SagaInstance
from common.utils import coerce_dict

from engine.step_writes import stage_fields, stage_json_keys

if TYPE_CHECKING:
    from tortoise.backends.base.client import BaseDBAsyncClient

SAGA_BLUEPRINT_FIELDS: tuple[str, ...] = ("frozen_steps", "loop_definitions")

# Every other column: status, context, loop_state, identity and labels.
SAGA_STATE_FIELDS: tuple[str, ...] = tuple(
    name for name in SagaInstance._meta.fields_db_projection if name not in SAGA_BLUEPRINT_FIELDS
)


async def lock_saga(
    trace_id: str,
    *,
    conn: BaseDBAsyncClient,
    namespace: str | None = None,
) -> SagaInstance | None:
    """``SELECT <state columns> … FOR UPDATE`` on one saga row (``None`` when absent).

    The blueprint columns are not read; see :func:`load_saga_fields`.
    """
    query = SagaInstance.filter(trace_id=trace_id)
    if namespace is not None:
        query = query.filter(namespace=namespace)
    return await query.using_db(conn).select_for_update().only(*SAGA_STATE_FIELDS).first()


async def load_saga_fields(saga: SagaInstance, *fields: str, conn: BaseDBAsyncClient) -> None:
    """Load ``fields`` onto ``saga`` if it does not carry them yet (one PK read, else none).

    A plain read suffices: callers hold the saga row lock, and the blueprint columns are
    immutable after start anyway. Goes through ``refresh_from_db`` so only the requested
    columns are read and assigned (staged / unsaved changes to other fields are untouched).
    """
    missing = [name for name in fields if not hasattr(saga, name)]
    if missing:
        await saga.refresh_from_db(fields=missing, using_db=conn)


# Per-instance cache of loop definitions read by ``load_loop_definition`` (immutable after start).
_LOOP_DEFS_ATTR = "_warden_loop_definitions"

_SAGA_TABLE = SagaInstance._meta.db_table


def _loop_definition_sql(dialect: str) -> str:
    """One loop's definition, with the loop id as a bind parameter (never spliced into SQL).

    Postgres (production) extracts the key server-side (``jsonb -> key``), so only that loop's
    definition leaves the database. SQLite (unit tests) filters ``json_each`` on the key.
    """
    if dialect == "postgres":
        return (
            f'SELECT "loop_definitions" -> $2 AS "loop_def" FROM "{_SAGA_TABLE}" '
            'WHERE "trace_id" = $1'
        )
    if dialect == "sqlite":
        return (
            f'SELECT j."value" AS "loop_def" FROM "{_SAGA_TABLE}" s, '
            'json_each(s."loop_definitions") j WHERE s."trace_id" = ? AND j."key" = ?'
        )
    raise NotImplementedError(f"loop definition read not implemented for dialect {dialect!r}")


def _decode_loop_definition(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str | bytes):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, dict) else None


async def load_loop_definition(
    saga: SagaInstance,
    loop_id: str,
    *,
    conn: BaseDBAsyncClient,
) -> dict[str, Any] | None:
    """``loop_definitions[loop_id]`` for ``saga`` (``None`` when absent).

    Reads that one key, not the column: a loop body step needs its own loop's definition,
    while the column carries every loop's body specs. Uses the column instead when the
    instance already carries it, and caches per instance (definitions never change).
    """
    if hasattr(saga, "loop_definitions"):
        loop_def = coerce_dict(saga.loop_definitions).get(loop_id)
        return loop_def if isinstance(loop_def, dict) else None
    cache: dict[str, dict[str, Any] | None] | None = getattr(saga, _LOOP_DEFS_ATTR, None)
    if cache is None:
        cache = {}
        # object.__setattr__: bookkeeping attribute, not a model field (bypasses Tortoise hooks).
        object.__setattr__(saga, _LOOP_DEFS_ATTR, cache)
    if loop_id not in cache:
        dialect = conn.capabilities.dialect
        params = [saga.trace_id, loop_id]
        rows = await conn.execute_query_dict(_loop_definition_sql(dialect), params)
        cache[loop_id] = _decode_loop_definition(rows[0]["loop_def"]) if rows else None
    return cache[loop_id]


def set_saga_step_entry(
    saga: SagaInstance,
    step_id: str,
    entry: dict[str, Any],
    *,
    empty_context: dict[str, Any],
) -> None:
    """Set ``saga.context["steps"][step_id] = entry`` and stage the write (not saved here).

    When the context already has a ``steps`` object, only that key is staged
    (``stage_json_keys``); the next saga save applies ``jsonb_set`` for that key. Otherwise
    (no context yet, or no ``steps`` object) the whole column is staged, starting from
    ``empty_context`` when the context is empty. The caller must save the saga later in the
    same transaction.
    """
    context = saga.context
    if isinstance(context, dict) and isinstance(context.get("steps"), dict):
        saga.context = {**context, "steps": {**context["steps"], step_id: entry}}
        stage_json_keys(saga, "context", "steps", step_id)
        return
    base = dict(context) if context else dict(empty_context)
    base["steps"] = {**(base.get("steps") or {}), step_id: entry}
    saga.context = base
    stage_fields(saga, "context")
