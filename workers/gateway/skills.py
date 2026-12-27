"""Skill playbooks: allowlist expansion and the ``load_skill`` tool."""

from __future__ import annotations

from typing import Any, NoReturn

from common.agent_adapter import ExecutionStepError
from common.error_details import build_step_error_details
from common.llm import ToolDefinition
from common.skills import LOAD_SKILL_TOOL_NAME, skills_definition_by_name
from workers.gateway.routes import VirtualRoute
from workers.step_context import union_tool_specs_with_skill_tools
from workers.tool_refusal import ToolCallRefused


def _raise_skill_error(code: str, message: str, **extra: Any) -> NoReturn:
    raise ExecutionStepError(
        message, error_details=build_step_error_details(code=code, message=message, **extra)
    )


def _skill_tool_names(doc: dict[str, Any]) -> list[str]:
    tools = doc.get("allowed_tools") or []
    return [str(t) for t in tools if str(t).strip()] if isinstance(tools, list) else []


def resolve_skills_for_step(
    *,
    skill_specs: list[dict[str, Any]],
    extras: list[dict[str, Any]],
    skills_definition: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Expand the tool allowlist with skill tools; return it with the allowed skill documents."""
    by_name = skills_definition_by_name(skills_definition)
    tool_names: list[str] = []
    documents: list[dict[str, Any]] = []
    for spec in skill_specs:
        skill_id = str(spec.get("name") or "").strip()
        if not skill_id:
            continue
        doc = by_name.get(skill_id)
        if doc is None:
            _raise_skill_error(
                "SKILL_NOT_FOUND",
                f"Skill {skill_id!r} missing from the step's pinned skills_definition",
                skill=skill_id,
            )
        tool_names.extend(_skill_tool_names(doc))
        documents.append(
            {
                "name": skill_id,
                "description": str(doc.get("description") or ""),
                "body": doc.get("body"),
            }
        )
    return union_tool_specs_with_skill_tools(extras=extras, skill_tool_names=tool_names), documents


def load_skill_route(documents: list[dict[str, Any]]) -> VirtualRoute:
    bodies = {doc["name"]: doc["body"] for doc in documents}

    async def _load(arguments: dict[str, Any]) -> str:
        skill_id = str(arguments["name"]).strip()
        if skill_id not in bodies:
            message = f"Skill {skill_id!r} is not on this step's skills.allow list"
            raise ToolCallRefused(
                message,
                error_details=build_step_error_details(
                    code="SKILL_NOT_ALLOWED",
                    message=message,
                    skill=skill_id,
                    allowed_skills=sorted(bodies),
                ),
            )
        body = bodies[skill_id]
        if not isinstance(body, str):
            _raise_skill_error("SKILL_NOT_FOUND", f"Skill {skill_id!r} has no body", skill=skill_id)
        return body

    return VirtualRoute(
        definition=ToolDefinition(
            name=LOAD_SKILL_TOOL_NAME,
            description=(
                "Load the full body of an allowed skill playbook by name. "
                "Call this before following a multi-step procedure described in allowed_skills."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Skill id to load (must be on the step skills.allow list).",
                    }
                },
                "required": ["name"],
            },
        ),
        handler=_load,
    )
