"""Shared arguments for ``ToolLifecycleHooks`` calls made while serving one step."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from common.plugins.context import db_conn_from_injection, execution_scope_from_injection

if TYPE_CHECKING:
    from common.plugins.context import ExecutionScope
    from tortoise.backends.base.client import BaseDBAsyncClient


@dataclass(frozen=True)
class HookContext:
    """Hooks need a scope to attribute events to; without one they are skipped."""

    scope: ExecutionScope | None = None
    conn: BaseDBAsyncClient | None = None
    worker_definition: Any = None

    @classmethod
    def from_injection(cls, context: dict[str, Any] | None) -> HookContext:
        return cls(
            scope=execution_scope_from_injection(context),
            conn=db_conn_from_injection(context),
            worker_definition=(context or {}).get("worker_definition"),
        )

    @property
    def kwargs(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "conn": self.conn,
            "worker_definition": self.worker_definition,
        }
