"""Deploy intern: hash stability, first-seen ref, load-by-pin."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from common.catalog_artifacts import (
    hash_prompt_body,
    intern_artifact,
    intern_step_blueprint_artifacts,
    load_prompt_template,
)
from common.models import CatalogArtifact, StepDefinition
from common.schemas.step import parse_step_blueprint
from engine.registry.service import RegistryService
from tests.factories import step_definition_body

if TYPE_CHECKING:
    from pathlib import Path

WORKER_YAML = """
kind: worker
name: intern-worker
namespace: default
version: "1.0.0"
provider: mock
model_name: demo
system_prompt: You are helpful.
tool_sources: []
adapter: langchain
"""


@pytest.mark.asyncio
async def test_intern_identical_bodies_share_row_and_keep_first_ref() -> None:
    first = await intern_artifact(
        namespace="default",
        kind="prompt",
        ref="first.j2",
        body="same text",
    )
    second = await intern_artifact(
        namespace="default",
        kind="prompt",
        ref="second.j2",
        body="same text",
    )
    assert first == second
    row = await CatalogArtifact.get(id=first)
    assert row.ref == "first.j2"
    assert row.content_hash == hash_prompt_body("same text")
    assert await CatalogArtifact.filter(kind="prompt").count() == 1


@pytest.mark.asyncio
async def test_step_deploy_interns_prompt_and_pins_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "greet.j2").write_text("Hello world\n", encoding="utf-8")
    monkeypatch.setenv("PROMPTS_ROOT", str(prompts))
    from common.config import get_settings

    get_settings.cache_clear()
    try:
        service = RegistryService()
        await service.register_manifest(WORKER_YAML)
        await service.register_manifest(
            """
kind: step
name: intern-greet
namespace: default
version: "1.0.0"
inputs: {}
step_kind: reason
worker: intern-worker
worker_version: "1.0.0"
prompt: greet.j2
tools:
  allow: []
"""
        )
        row = await StepDefinition.get(name="intern-greet", version="1.0.0")
        assert row.body["prompt"] == "greet.j2"
        pin = row.body.get("prompt_artifact_id")
        assert pin
        art = await CatalogArtifact.get(id=pin)
        assert art.kind == "prompt"
        assert art.body == {"text": "Hello world\n"}
        (prompts / "greet.j2").write_text("Hello world EDITED\n", encoding="utf-8")
        from types import SimpleNamespace

        loaded = await load_prompt_template(SimpleNamespace(span_id="x", prompt_artifact_id=pin))
        assert loaded == "Hello world\n"
        assert "EDITED" not in loaded
    finally:
        monkeypatch.delenv("PROMPTS_ROOT", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_intern_step_dry_run_does_not_persist(tmp_path: Path) -> None:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "noop.j2").write_text("No-op prompt\n", encoding="utf-8")
    blueprint = parse_step_blueprint(step_definition_body(name="dry", worker="w", prompt="noop.j2"))
    pins = await intern_step_blueprint_artifacts(
        blueprint=blueprint,
        prompts_root=str(prompts),
        skills_root=None,
        policies_root=None,
        schemas_root=None,
        persist=False,
    )
    assert pins == {}
    assert await CatalogArtifact.all().count() == 0
