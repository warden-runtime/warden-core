"""Adapter/runtime tests for skills resolution and allowlist union."""

from __future__ import annotations

import pytest
from common.agent_adapter import ExecutionStepError
from workers.gateway.skills import resolve_skills_for_step

_TRIAGE_DOC = {
    "name": "triage",
    "description": "Classify issues.",
    "allowed_tools": ["github.get_issue"],
    "body": "Body here.",
}


def test_resolve_skills_fail_fast_missing():
    with pytest.raises(ExecutionStepError) as ei:
        resolve_skills_for_step(
            skill_specs=[{"name": "missing"}],
            extras=[],
            skills_definition=[],
        )
    assert ei.value.error_details is not None
    assert ei.value.error_details.get("code") == "SKILL_NOT_FOUND"
    assert ei.value.error_details.get("code") != "worker_config_load_failed"


def test_resolve_skills_union_and_index():
    tools, documents = resolve_skills_for_step(
        skill_specs=[{"name": "triage"}],
        extras=[{"name": "github_get_issue", "output_schema": {"type": "object"}}],
        skills_definition=[_TRIAGE_DOC],
    )
    assert documents == [
        {"name": "triage", "description": "Classify issues.", "body": "Body here."}
    ]
    assert len(tools) == 1
    assert tools[0].get("output_schema") == {"type": "object"}
