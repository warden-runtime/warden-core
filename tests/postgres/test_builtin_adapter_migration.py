"""Migration 021 renames the adapter and drops Claude temperatures in stored workers."""

from __future__ import annotations

import asyncio

import pytest
from common.models import WorkerDefinition
from tests.factories import worker_definition_body
from tortoise import Tortoise

pytestmark = pytest.mark.postgres


async def test_stored_workers_are_updated(migrations_dir) -> None:
    for name, provider, adapter in (
        ("claude", "anthropic", "langchain"),
        ("gpt", "openai", "langchain"),
        ("custom", "openai", "mine"),
    ):
        body = worker_definition_body(name=name, provider=provider, adapter=adapter)
        await WorkerDefinition.create(name=name, namespace="default", version="1.0.0", body=body)

    sql = await asyncio.to_thread((migrations_dir / "021_builtin_adapter.sql").read_text)
    await Tortoise.get_connection("default").execute_script(sql)

    bodies = {row.name: row.body for row in await WorkerDefinition.all()}
    assert bodies["claude"]["adapter"] == "builtin"
    assert "temperature" not in bodies["claude"]
    assert (bodies["gpt"]["adapter"], bodies["gpt"]["temperature"]) == ("builtin", 0.0)
    assert bodies["custom"]["adapter"] == "mine"
