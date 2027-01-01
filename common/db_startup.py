"""Database startup checks for migration-only runtime paths."""

from __future__ import annotations

import logging
from urllib.parse import parse_qs, urlparse

from tortoise import connections

logger = logging.getLogger(__name__)

# Tortoise's asyncpg pool default when ``DB_URL`` has no ``?maxsize=``.
TORTOISE_DEFAULT_POOL_MAXSIZE = 5

REQUIRED_CORE_TABLES: tuple[str, ...] = (
    "saga_definitions",
    "step_definitions",
    "worker_definitions",
    "catalog_artifacts",
    "saga_instances",
    "saga_step_instances",
    "saga_children",
    "outbox_events",
    "processed_commands",
)

REQUIRED_CORE_COLUMNS: dict[str, tuple[str, ...]] = {
    # Baseline schema column; catches partial migration state early.
    "saga_step_instances": (
        "max_turns",
        "max_step_tokens",
        "max_completion_tokens",
        "execution_timing",
        "pending_engine_timing",
        "execution_usage",
        "forward_seq",
        "loop_id",
        "iteration",
        "skills_allow",
        "tools_bind",
        "step_definition_name",
        "step_definition_version",
        "input_ports",
        "prompt_artifact_id",
        "skills_artifact_ids",
        "policy_artifact_id",
        "output_schema_artifact_id",
        "output_schema_ref",
        "on_failure_strategy",
        "compensation_definition_name",
        "compensation_definition_version",
        "call_sent_key",
    ),
    "saga_instances": (
        "frozen_steps",
        "loop_definitions",
        "loop_state",
        "parent_trace_id",
        "definition_name",
        "definition_version",
    ),
    "saga_definitions": ("body", "is_active"),
    "step_definitions": ("body", "is_active"),
    "worker_definitions": ("body", "is_active"),
    "processed_commands": ("heartbeat_at",),
}


async def _table_exists(*, table: str) -> bool:
    conn = connections.get("default")
    if conn.capabilities.dialect == "postgres":
        rows = await conn.execute_query_dict(
            "SELECT to_regclass($1) AS regclass",
            [table],
        )
        return bool(rows and rows[0].get("regclass"))
    rows = await conn.execute_query_dict(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        [table],
    )
    return bool(rows)


async def _missing_columns(*, table: str, columns: tuple[str, ...]) -> list[str]:
    conn = connections.get("default")
    if conn.capabilities.dialect == "postgres":
        rows = await conn.execute_query_dict(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = $1
            """,
            [table],
        )
        present = {str(r.get("column_name")) for r in rows}
    else:
        rows = await conn.execute_query_dict(f"PRAGMA table_info({table})")
        present = {str(r.get("name")) for r in rows}
    return [c for c in columns if c not in present]


async def assert_core_schema_ready() -> None:
    """Fail fast when runtime tables/columns are missing.

    Runtime services must not create schema at startup; migrations are required.
    """
    missing_tables: list[str] = []
    for table in REQUIRED_CORE_TABLES:
        if not await _table_exists(table=table):
            missing_tables.append(table)
    if missing_tables:
        raise RuntimeError(
            "Database schema is not initialized (missing tables: "
            f"{', '.join(sorted(missing_tables))}). "
            "Run `make up` (migrate runs via Compose), or `make migrate` / "
            "`make migrate-compose` when only Postgres is up."
        )

    missing_details: dict[str, list[str]] = {}
    for table, cols in REQUIRED_CORE_COLUMNS.items():
        missing = await _missing_columns(table=table, columns=cols)
        if missing:
            missing_details[table] = missing
    if missing_details:
        detail = ", ".join(f"{t}[{', '.join(cols)}]" for t, cols in missing_details.items())
        raise RuntimeError(
            "Database schema is out of date (missing columns: "
            f"{detail}). Run `make migrate` before startup."
        )


def db_pool_maxsize(db_url: str) -> int:
    """Connection-pool max size Tortoise uses for ``db_url`` (``?maxsize=`` or its default)."""
    raw = parse_qs(urlparse(db_url).query).get("maxsize", [""])[-1]
    try:
        return int(raw) if raw else TORTOISE_DEFAULT_POOL_MAXSIZE
    except ValueError:
        return TORTOISE_DEFAULT_POOL_MAXSIZE


def warn_if_pool_too_small(*, db_url: str, max_in_flight: int, setting: str) -> bool:
    """Log a warning when ``max_in_flight`` handlers cannot all hold a pooled connection.

    Every in-flight outbox handler holds one connection for its transaction, and the process
    also needs connections for its API / reap loops — so the pool must be *larger* than
    ``max_in_flight``. An undersized pool is not a deadlock (handlers wait for a connection),
    but the extra concurrency is wasted and the API stalls behind ingest. Returns True when
    it warned.
    """
    pool = db_pool_maxsize(db_url)
    if max_in_flight < pool:
        return False
    logger.warning(
        "%s=%d but the DB connection pool allows only %d connection(s); in-flight handlers "
        "and API / reap traffic will queue for connections. Add ?maxsize=%d (or more) to "
        "DB_URL, or lower %s.",
        setting,
        max_in_flight,
        pool,
        max_in_flight + 2,
        setting,
    )
    return True
