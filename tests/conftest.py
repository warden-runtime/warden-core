# tests/conftest.py
import os
from pathlib import Path

import pytest
from tortoise import Tortoise
from tortoise.backends.base.executor import EXECUTOR_CACHE

# Ensure PROMPTS_ROOT is set for saga engine tests (file-based prompts)
_project_root = Path(__file__).resolve().parent.parent
_prompts_dir = _project_root / "tests" / "fixtures" / "prompts"
if _prompts_dir.is_dir():
    os.environ.setdefault("PROMPTS_ROOT", str(_prompts_dir))


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _oss_plugin_registry():
    """OSS tests use NoOp plugin defaults unless a test registers hooks explicitly."""
    from common.plugins import reset_registry

    reset_registry()
    yield
    reset_registry()


@pytest.fixture(autouse=True)
def _lost_write_guard(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """Fail a test if an engine transaction commits with a model field changed in memory but
    never saved (guards partial ``save(update_fields=...)``; see tests/lost_write_guard.py)."""
    if request.node.get_closest_marker("allow_unsaved_mutations"):
        yield
        return
    from tests.lost_write_guard import install

    violations: list[str] = []
    install(monkeypatch, violations)
    yield
    assert not violations, "Lost writes detected:\n  " + "\n  ".join(dict.fromkeys(violations))


@pytest.fixture(autouse=True)
async def initialize_tests():
    """In-memory SQLite with OSS models only."""
    # Tortoise caches INSERT/UPDATE SQL per (connection, schema, table), not per backend: after
    # a Postgres test, cached ``$n`` placeholders would reach SQLite (mirror of the clear in
    # tests/postgres/conftest.py).
    EXECUTOR_CACHE.clear()
    await Tortoise.init(
        db_url="sqlite://:memory:",
        modules={"models": ["common.models"]},
    )
    await Tortoise.generate_schemas()
    yield
    await Tortoise.close_connections()
