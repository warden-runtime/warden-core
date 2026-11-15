"""SQL round-trip recorder for Postgres query-budget tests.

Wraps asyncpg ``Connection`` methods (the layer Tortoise's asyncpg backend uses) so a test
can assert how many statements an engine path issues and how many rows it reads or locks
per table — deterministic counts that catch performance regressions without timing.

Usage (via the ``sql_recorder`` fixture in ``conftest.py``)::

    async with sql_recorder.recording():
        await process_saga_event(event)
    assert sql_recorder.rows_read("saga_step_instances", locked=False) == 0
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import asyncpg
import asyncpg.connection

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_WRAPPED_METHODS = ("fetch", "fetchrow", "fetchval", "execute", "executemany")
_RE_TABLE = {
    "UPDATE": re.compile(r'^\s*UPDATE\s+"?(\w+)"?', re.I),
    "INSERT": re.compile(r'^\s*INSERT\s+INTO\s+"?(\w+)"?', re.I),
    "DELETE": re.compile(r'^\s*DELETE\s+FROM\s+"?(\w+)"?', re.I),
    "SELECT": re.compile(r'\bFROM\s+"?(\w+)"?', re.I),
}


@dataclass(frozen=True)
class RecordedStatement:
    kind: str  # SELECT / INSERT / UPDATE / DELETE / BEGIN / COMMIT / SAVEPOINT / ...
    table: str  # first table referenced ("-" when none)
    locked: bool  # SELECT ... FOR UPDATE
    rows: int  # rows returned (SELECT) — 0 for writes / utility statements
    sql: str
    span_ids: tuple[str, ...] = ()  # ``span_id`` of returned rows (step rows), when selected
    set_columns: tuple[str, ...] = ()  # UPDATE ... SET column list
    args: tuple[Any, ...] = ()  # bind parameters ($1, $2, ...)


def _kind(sql: str) -> str:
    head = sql.lstrip().split(None, 1)
    return head[0].upper().rstrip(";") if head else "?"


@dataclass
class SqlRecorder:
    statements: list[RecordedStatement] = field(default_factory=list)
    _active: bool = False

    def _record(self, sql: str, result: Any, args: tuple[Any, ...] = ()) -> None:
        kind = _kind(sql)
        rx = _RE_TABLE.get(kind)
        m = rx.search(sql) if rx else None
        records: list[asyncpg.Record] = []
        if kind == "SELECT":
            if isinstance(result, list):
                records = result
            elif isinstance(result, asyncpg.Record):
                records = [result]
        rows = len(records)
        span_ids = tuple(str(r["span_id"]) for r in records if "span_id" in r.keys())
        set_columns: tuple[str, ...] = ()
        if kind == "UPDATE":
            set_clause = sql.split(" SET ", 1)[-1].split(" WHERE ", 1)[0]
            set_columns = tuple(re.findall(r'"(\w+)"\s*=', set_clause))
        self.statements.append(
            RecordedStatement(
                kind=kind,
                table=m.group(1) if m else "-",
                locked=kind == "SELECT" and "FOR UPDATE" in sql.upper(),
                rows=rows,
                sql=sql,
                span_ids=span_ids,
                set_columns=set_columns,
                args=tuple(args),
            )
        )

    @contextlib.asynccontextmanager
    async def recording(self) -> AsyncIterator[SqlRecorder]:
        """Record statements issued inside the block (setup outside it is not counted)."""
        self.statements.clear()
        self._active = True
        try:
            yield self
        finally:
            self._active = False

    # --- queries over recorded statements ----------------------------------------------
    def count(self, kind: str | None = None, table: str | None = None) -> int:
        return sum(
            1
            for s in self.statements
            if (kind is None or s.kind == kind) and (table is None or s.table == table)
        )

    def rows_read(self, table: str, *, locked: bool | None = None) -> int:
        """Rows returned by SELECTs on ``table`` (optionally only locked / unlocked reads)."""
        return sum(
            s.rows
            for s in self.statements
            if s.kind == "SELECT" and s.table == table and (locked is None or s.locked == locked)
        )

    def columns_updated(self, table: str | None = None) -> set[str]:
        """Union of columns written by UPDATE statements (optionally on one table)."""
        return {
            c
            for s in self.statements
            if s.kind == "UPDATE" and (table is None or s.table == table)
            for c in s.set_columns
        }

    def selects_column(self, table: str, column: str) -> list[RecordedStatement]:
        """SELECTs on ``table`` whose projection (the part before ``FROM``) names ``column``."""
        rx = re.compile(rf'"{column}"')
        return [
            s
            for s in self.statements
            if s.kind == "SELECT" and s.table == table and rx.search(s.sql.split(" FROM ", 1)[0])
        ]

    def rows_read_more_than_once(self, table: str) -> dict[str, int]:
        """``span_id`` → times loaded, for rows of ``table`` fetched more than once."""
        seen: dict[str, int] = {}
        for s in self.statements:
            if s.kind == "SELECT" and s.table == table:
                for span_id in s.span_ids:
                    seen[span_id] = seen.get(span_id, 0) + 1
        return {k: v for k, v in seen.items() if v > 1}

    def updates_per_row(self, table: str, pk: str) -> dict[Any, int]:
        """Primary key → number of single-row ``UPDATE … WHERE "<pk>"=$n`` statements on it.

        Bulk updates (other WHERE shapes) are not attributed to a row and are ignored.
        """
        rx = re.compile(rf'WHERE\s+"{pk}"\s*=\s*\$(\d+)\s*$')
        counts: dict[Any, int] = {}
        for s in self.statements:
            if s.kind != "UPDATE" or s.table != table:
                continue
            m = rx.search(s.sql)
            if m is None:
                continue
            key = s.args[int(m.group(1)) - 1]
            counts[key] = counts.get(key, 0) + 1
        return counts

    def describe(self) -> str:
        """Human-readable statement list for assertion messages."""
        return "\n".join(
            f"  {s.kind:<7} {s.table:<26} rows={s.rows:<4} {'FOR UPDATE' if s.locked else ''}"
            for s in self.statements
        )


def install(recorder: SqlRecorder, monkeypatch: Any) -> None:
    """Wrap asyncpg Connection methods for the duration of a test (monkeypatch restores)."""
    cls = asyncpg.connection.Connection
    for name in _WRAPPED_METHODS:
        original = getattr(cls, name)

        async def wrapper(self, query, *args, __original=original, __name=name, **kwargs):  # type: ignore[no-untyped-def]
            result = await __original(self, query, *args, **kwargs)
            if recorder._active:
                # executemany's args are a batch of rows, not one statement's parameters.
                recorder._record(query, result, args if __name != "executemany" else ())
            return result

        monkeypatch.setattr(cls, name, wrapper)
