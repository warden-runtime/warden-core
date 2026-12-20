"""Test-only lost-write guard for engine transactions.

Engine code persists model instances with ``save(update_fields=[...])`` to avoid rewriting
whole rows. The risk of partial saves is a *lost write*: a field changed in memory that no
later save includes, so the change silently never reaches the database.

This guard detects exactly that. It snapshots every model instance's field values when the
instance is loaded from the DB, created, saved (the saved fields) or refreshed. When an
engine transaction (outermost ``in_transaction`` in the patched modules) commits, every
instance loaded/created inside it must have no field whose in-memory value differs from
its last persisted snapshot. Violations are collected and fail the test at teardown.

Opt out per test with ``@pytest.mark.allow_unsaved_mutations`` (use sparingly, with a reason).
"""

from __future__ import annotations

import contextvars
import copy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from tortoise.models import Model

# Modules whose ``in_transaction`` wraps engine state transitions.
GUARDED_MODULES = (
    "engine.logic",
    "engine.child_sagas",
    "engine.api.saga_start",
    "engine.hitl_decisions",
    "engine.recovery_idempotency",
)

_SNAPSHOT_ATTR = "_lost_write_guard_snapshot"
_MISSING = object()


@dataclass
class _Scope:
    instances: list[Model] = field(default_factory=list)
    seen: set[int] = field(default_factory=set)

    def add(self, instance: Model) -> None:
        if id(instance) not in self.seen:
            self.seen.add(id(instance))
            self.instances.append(instance)


_scope: contextvars.ContextVar[_Scope | None] = contextvars.ContextVar("lw_scope", default=None)
_depth: contextvars.ContextVar[int] = contextvars.ContextVar("lw_depth", default=0)


def _db_fields(instance: Model) -> list[str]:
    meta = instance._meta
    return [f for f in meta.fields_db_projection if f != meta.pk_attr]


def _norm(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    return value


def _snapshot(instance: Model, fields: list[str] | None = None) -> None:
    snap: dict[str, Any] = getattr(instance, _SNAPSHOT_ATTR, None) or {}
    for name in fields if fields is not None else _db_fields(instance):
        value = getattr(instance, name, _MISSING)  # _MISSING: not loaded (partial model)
        # Never deepcopy the sentinel: a copy is a new object and would compare as changed.
        snap[name] = value if value is _MISSING else copy.deepcopy(_norm(value))
    object.__setattr__(instance, _SNAPSHOT_ATTR, snap)


def _track(instance: Model) -> None:
    scope = _scope.get()
    if scope is not None:
        scope.add(instance)


def unsaved_fields(instance: Model) -> list[str]:
    snap = getattr(instance, _SNAPSHOT_ATTR, None)
    if snap is None:
        return []
    return [name for name, old in snap.items() if _norm(getattr(instance, name, _MISSING)) != old]


class _GuardedTransaction:
    def __init__(self, inner: Any, violations: list[str]) -> None:
        self._inner = inner
        self._violations = violations
        self._tokens: list[tuple[contextvars.ContextVar, contextvars.Token]] = []

    async def __aenter__(self) -> Any:
        depth = _depth.get()
        if depth == 0:
            self._tokens.append((_scope, _scope.set(_Scope())))
        self._tokens.append((_depth, _depth.set(depth + 1)))
        return await self._inner.__aenter__()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        scope = _scope.get()
        outermost = _depth.get() == 1
        try:
            return await self._inner.__aexit__(exc_type, exc, tb)
        finally:
            if outermost and exc_type is None and scope is not None:
                for instance in scope.instances:
                    for name in unsaved_fields(instance):
                        self._violations.append(
                            f"{type(instance).__name__}(pk={instance.pk!r}).{name} changed in "
                            "memory but never saved in the engine transaction"
                        )
            for var, token in reversed(self._tokens):
                var.reset(token)


def install(monkeypatch: Any, violations: list[str]) -> None:
    """Patch Model load/save/refresh hooks and engine ``in_transaction`` names."""
    import importlib

    orig_init = Model.__dict__["_init_from_db"].__func__

    def _init_from_db(cls: type[Model], **kwargs: Any) -> Model:
        instance = orig_init(cls, **kwargs)
        _snapshot(instance)
        _track(instance)
        return instance

    monkeypatch.setattr(Model, "_init_from_db", classmethod(_init_from_db))

    orig_save = Model.save

    async def save(
        self: Model, using_db: Any = None, update_fields: Any = None, *args: Any, **kwargs: Any
    ) -> None:
        was_saved = self._saved_in_db
        await orig_save(self, using_db, update_fields, *args, **kwargs)
        _snapshot(self, list(update_fields) if (update_fields and was_saved) else None)
        _track(self)

    monkeypatch.setattr(Model, "save", save)

    orig_refresh = Model.refresh_from_db

    async def refresh_from_db(self: Model, *args: Any, **kwargs: Any) -> None:
        await orig_refresh(self, *args, **kwargs)
        # Only the refreshed fields now match the DB: re-snapshotting every field would
        # mark unrelated unsaved in-memory changes as persisted (e.g. a lazy blueprint load
        # via ``engine.saga_rows.load_saga_fields`` while status/context are staged).
        fields = kwargs.get("fields", args[0] if args else None)
        _snapshot(self, list(fields) if fields else None)

    monkeypatch.setattr(Model, "refresh_from_db", refresh_from_db)

    # Key-level JSON and bulk writes in ``engine.step_writes`` bypass ``Model.save``; they
    # report what they wrote through ``_written`` (a production no-op).
    import engine.step_writes as step_writes

    orig_written = step_writes._written

    def _written(instance: Model, fields: Any) -> None:
        orig_written(instance, fields)
        _snapshot(instance, list(fields))
        _track(instance)

    monkeypatch.setattr(step_writes, "_written", _written)

    for module_name in GUARDED_MODULES:
        module = importlib.import_module(module_name)
        orig_in_transaction = module.in_transaction

        def guarded(
            *args: Any, __orig: Any = orig_in_transaction, **kwargs: Any
        ) -> _GuardedTransaction:
            return _GuardedTransaction(__orig(*args, **kwargs), violations)

        monkeypatch.setattr(module, "in_transaction", guarded)
