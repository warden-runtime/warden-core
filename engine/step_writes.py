"""Coalesced row writes inside one engine transaction.

Engine transitions often mutate the same row in several places (dispatch may set
``status``/``started_at``, then ``resolved_arguments``, then ``pending_engine_timing``).
Callers *stage* those fields on the in-memory instance; the next save of that instance
writes them together as one UPDATE.

Rules for staging (a missed rule loses or overwrites a write):

* Stage only on an instance that will itself be saved later in the same transaction (every
  engine save of step rows goes through :func:`save_fields`, which writes staged fields too).
* Do not stage if the row is re-read (as a new instance or by a SQL predicate) before that
  save — the database does not see staged values yet.
* Whoever stages must guarantee a final :func:`flush_staged` on its normal exit path
  (``trigger_step`` does this for everything staged before or during dispatch).

Tests enforce the first and last rule: the lost-write guard (``tests/lost_write_guard.py``)
fails any engine transaction that commits with a changed-but-unsaved field.

**Key-level JSON writes.** For a JSON column that only gains or replaces a few keys of one
object section (``saga.context["steps"][<step_id>]`` on step completion),
:func:`stage_json_keys` stages those keys and the next save applies
``jsonb_set(col, '{section}', col->'section' || <changed keys>)`` on Postgres — only the
changed keys are sent. The in-memory value is always the full, current document (change it
first, then stage); a later whole-column write of the same field supersedes staged keys.
SQLite (unit tests only) writes the whole column.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from tortoise.backends.base.client import BaseDBAsyncClient
    from tortoise.models import Model

_STAGED_ATTR = "_warden_staged_fields"
# field -> (section, {key: None}) staged by ``stage_json_keys``
_STAGED_KEYS_ATTR = "_warden_staged_json_keys"


def _written(instance: Model, fields: Iterable[str]) -> None:
    """Observer: ``fields`` of ``instance`` now match the database. No-op in production.

    Called after every write made here. The test lost-write guard patches it to re-snapshot
    written fields, since key-level and bulk writes do not go through ``Model.save``.
    """


def stage_fields(instance: Model, *fields: str) -> None:
    """Record in-memory changes to ``fields`` to be written by the next :func:`save_fields`."""
    staged: dict[str, None] | None = getattr(instance, _STAGED_ATTR, None)
    if staged is None:
        staged = {}
        # object.__setattr__: bookkeeping attribute, not a model field (bypasses Tortoise hooks).
        object.__setattr__(instance, _STAGED_ATTR, staged)
    for name in fields:
        staged[name] = None


def staged_fields(instance: Model) -> tuple[str, ...]:
    return tuple(getattr(instance, _STAGED_ATTR, None) or ())


def stage_json_keys(instance: Model, field: str, section: str, *keys: str) -> None:
    """Stage ``instance.<field>[section][key]`` for each key as a key-level write.

    Change the in-memory document first (``instance.<field>`` stays the full value); the next
    :func:`save_fields` of ``instance`` writes only these keys on Postgres. One section per
    field per save (staging a different section of the same field raises).
    """
    staged: dict[str, tuple[str, dict[str, None]]] | None = getattr(
        instance, _STAGED_KEYS_ATTR, None
    )
    if staged is None:
        staged = {}
        object.__setattr__(instance, _STAGED_KEYS_ATTR, staged)
    current = staged.get(field)
    if current is not None and current[0] != section:
        raise ValueError(
            f"{field}: keys of section {current[0]!r} already staged, cannot stage {section!r}"
        )
    section_keys = current[1] if current is not None else {}
    section_keys.update(dict.fromkeys(keys))
    staged[field] = (section, section_keys)


def _staged_json_keys(instance: Model) -> dict[str, tuple[str, dict[str, None]]]:
    return dict(getattr(instance, _STAGED_KEYS_ATTR, None) or {})


def _clear_staged(instance: Model) -> None:
    object.__setattr__(instance, _STAGED_ATTR, None)
    object.__setattr__(instance, _STAGED_KEYS_ATTR, None)


async def save_fields(
    instance: Model,
    *,
    conn: BaseDBAsyncClient,
    fields: Iterable[str] = (),
) -> None:
    """One UPDATE writing ``fields`` plus everything staged on ``instance``; then clear staged.

    Staged JSON keys (:func:`stage_json_keys`) are written key-level in the same UPDATE, unless
    the field is also written whole. No-op when there is nothing to write (Tortoise treats an
    empty ``update_fields`` as "save every column", which must never happen here).
    """
    to_write = dict.fromkeys([*staged_fields(instance), *fields])
    json_keys = {f: v for f, v in _staged_json_keys(instance).items() if f not in to_write}
    if json_keys and conn.capabilities.dialect != "postgres":
        to_write.update(dict.fromkeys(json_keys))  # SQLite (tests): whole-column write
        json_keys = {}
    if not to_write and not json_keys:
        return
    if json_keys:
        await _update_with_json_keys(instance, list(to_write), json_keys, conn=conn)
    else:
        await instance.save(using_db=conn, update_fields=list(to_write))
    _clear_staged(instance)
    _written(instance, [*to_write, *json_keys])


def _json_keys_expression(column: str, section_param: int, keys_param: int) -> str:
    """``column`` with the staged keys of one object section replaced (Postgres ``jsonb``).

    A non-object document or section is treated as ``{}`` (callers only stage keys of an
    existing object section, so this is defensive). Section and keys are bind parameters.
    """
    doc = f'"{column}"'
    obj = f"CASE WHEN jsonb_typeof({doc}) = 'object' THEN {doc} ELSE '{{}}'::jsonb END"
    sec = f"{doc} -> ${section_param}::text"
    sec_obj = f"CASE WHEN jsonb_typeof({sec}) = 'object' THEN {sec} ELSE '{{}}'::jsonb END"
    return f"jsonb_set({obj}, ARRAY[${section_param}::text], {sec_obj} || ${keys_param}::jsonb)"


async def _update_with_json_keys(
    instance: Model,
    whole: list[str],
    json_keys: dict[str, tuple[str, dict[str, None]]],
    *,
    conn: BaseDBAsyncClient,
) -> None:
    """One ``UPDATE`` (Postgres): ``whole`` fields by value, staged keys by ``jsonb_set``.

    Values go through each field's ``to_db_value`` (same encoding as ``Model.save``).
    """
    meta = instance._meta
    params: list[Any] = []
    assignments: list[str] = []
    for name in whole:
        params.append(meta.fields_map[name].to_db_value(getattr(instance, name), instance))
        assignments.append(f'"{meta.fields_db_projection[name]}"=${len(params)}')
    for name, (section, keys) in json_keys.items():
        document = getattr(instance, name)
        changed = {key: document[section][key] for key in keys}
        params.append(section)
        section_param = len(params)
        params.append(meta.fields_map[name].to_db_value(changed, instance))
        column = meta.fields_db_projection[name]
        expression = _json_keys_expression(column, section_param, len(params))
        assignments.append(f'"{column}"={expression}')
    params.append(instance.pk)
    sql = (
        f'UPDATE "{meta.db_table}" SET {",".join(assignments)} '
        f'WHERE "{meta.db_pk_column}"=${len(params)}'
    )
    await conn.execute_query(sql, params)


async def save_many(
    instances: Sequence[Model],
    *,
    conn: BaseDBAsyncClient,
    fields: Sequence[str],
) -> None:
    """Write ``fields`` of several rows of one model in one statement (per-row values).

    Each instance must have nothing else staged. One row is a plain :func:`save_fields`.
    """
    if not instances:
        return
    for instance in instances:
        if staged_fields(instance) or _staged_json_keys(instance):
            raise ValueError(f"{instance!r} has staged changes; save_many writes only {fields}")
    if len(instances) == 1:
        await save_fields(instances[0], conn=conn, fields=fields)
        return
    model = type(instances[0])
    await model.bulk_update(list(instances), fields=list(fields), using_db=conn)
    for instance in instances:
        _written(instance, fields)


async def flush_staged(instance: Model, *, conn: BaseDBAsyncClient) -> None:
    """Write any still-staged fields (no-op when nothing is staged)."""
    await save_fields(instance, conn=conn)
