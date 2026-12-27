"""``ToolGateway``: one step's governed access to tools."""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any

from common.agent_adapter import ExecutionStepError
from common.compensation_context import WARDEN_TOOL_IDEMPOTENCY_KEY
from common.error_details import build_step_error_details
from common.skills import LOAD_SKILL_TOOL_NAME
from common.utils import unwrap_execution_step_error
from workers.gateway.arguments import admit_exact_arguments, admit_model_arguments
from workers.gateway.discovery import discover_routes
from workers.gateway.hooks import HookContext
from workers.gateway.routes import ToolResult, ToolRoute, with_idempotency_argument
from workers.gateway.skills import load_skill_route, resolve_skills_for_step

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Sequence

    from common.llm import ToolDefinition
    from common.resource_specs import ResourceSpec
    from common.schemas.worker import WorkerBlueprint

SUBMIT_TOOL_NAME = "_submit"
_RESERVED_NAMES = (SUBMIT_TOOL_NAME, LOAD_SKILL_TOOL_NAME)


def tool_not_allowed_error(name: str, allowed: Iterable[str]) -> ExecutionStepError:
    names = sorted(allowed)
    message = f"Tool {name!r} not in allowlist. Allowed: {', '.join(names) or '(none)'}."
    return ExecutionStepError(
        message,
        tool=name,
        error_details=build_step_error_details(
            code="TOOL_NOT_ALLOWED",
            message=message,
            tool=name,
            disallowed_tools=[name],
            allowed_tools=names,
        ),
    )


@asynccontextmanager
async def _mcp_connections() -> AsyncIterator[AsyncExitStack]:
    """Hold MCP sessions open; their task groups wrap step errors, so unwrap those."""
    try:
        async with AsyncExitStack() as stack:
            yield stack
    except ExceptionGroup as group:
        step_error = unwrap_execution_step_error(group)
        if step_error is None:
            raise
        raise step_error from group


def _reject_reserved_names(tool_specs: Sequence[dict[str, Any]]) -> None:
    for spec in tool_specs:
        if spec.get("name") in _RESERVED_NAMES:
            raise ExecutionStepError(
                f"MCP tool name {spec['name']!r} is reserved; rename the tool in tools.allow.",
                error_details={"code": "reserved_tool_name", "tool": spec["name"]},
            )


class ToolGateway:
    """Everything a step may call, and the only way to call it.

    Every call goes through the same checks whoever makes it: allowlist, saga-bound
    arguments, the tool's own schema, hooks, idempotency key, output schema.
    """

    def __init__(
        self,
        routes: Iterable[ToolRoute],
        *,
        bound_arguments: dict[str, Any] | None = None,
        skills: list[dict[str, str]] | None = None,
    ) -> None:
        self._routes = {route.definition.name: route for route in routes}
        self._bound = dict(bound_arguments or {})
        self.skills = skills or []

    @classmethod
    @asynccontextmanager
    async def open(
        cls,
        *,
        worker_definition: WorkerBlueprint,
        tool_specs: list[dict[str, Any]],
        resource_specs: list[ResourceSpec] | None = None,
        skill_specs: list[dict[str, Any]] | None = None,
        bound_arguments: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> AsyncIterator[ToolGateway]:
        """Connect to the worker's MCP sources for the duration of one step.

        Args:
            worker_definition: Supplies ``tool_sources``.
            tool_specs: The step's ``tools.allow`` entries.
            resource_specs: The step's ``resources.allow`` entries.
            skill_specs: The step's ``skills.allow`` entries; their tools join the allowlist.
            bound_arguments: ``tools.bind`` values, hidden from the agent and forced on calls.
            context: Worker injection context (scope, ``saga_vars``, ``skills_definition``).

        Raises:
            ExecutionStepError: A name is reserved, or an allowed tool, resource, or skill
                cannot be served.
        """
        ctx = context or {}
        bound = dict(bound_arguments or {})
        effective_specs, skill_docs = list(tool_specs), []
        if skill_specs:
            effective_specs, skill_docs = resolve_skills_for_step(
                skill_specs=skill_specs,
                extras=effective_specs,
                skills_definition=ctx.get("skills_definition"),
            )
        _reject_reserved_names(effective_specs)
        async with _mcp_connections() as stack:
            routes = await discover_routes(
                worker_definition=worker_definition,
                tool_specs=effective_specs,
                resource_specs=resource_specs,
                hidden_arguments=set(bound),
                saga_vars=ctx.get("saga_vars") or {},
                hooks=HookContext.from_injection(ctx),
                stack=stack,
            )
            if skill_docs:
                routes.append(load_skill_route(skill_docs))
            yield cls(
                routes,
                bound_arguments=bound,
                skills=[{"name": d["name"], "description": d["description"]} for d in skill_docs],
            )

    @property
    def tools(self) -> list[ToolDefinition]:
        """Tools as the agent should see them: provider-safe names, bound arguments hidden."""
        return [route.definition for route in self._routes.values()]

    def tool_id(self, name: str) -> str:
        """Original MCP id for an agent-facing tool name."""
        route = self._routes.get(name)
        return route.tool_id if route is not None else name

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Run a model-authored call.

        Raises:
            ToolArgumentsRejected: The model can correct its arguments and call again.
            ExecutionStepError: The call is not allowed, or cannot be served.
        """
        route = self._route(name)
        admitted, problem = admit_model_arguments(
            arguments, tool=route.tool_id, input_schema=route.input_schema, bound=self._bound
        )
        return await route.run(admitted, problem=problem, idempotency_key=None)

    async def call_exact(
        self, name: str, arguments: dict[str, Any], *, idempotency_key: str | None
    ) -> ToolResult:
        """Run a saga-authored call: no repair, so the tool gets what policy and review saw.

        A ``warden_idempotency_key`` in ``arguments`` replaces ``idempotency_key``.
        """
        route = self._route(name)
        authored = dict(arguments)
        key = authored.pop(WARDEN_TOOL_IDEMPOTENCY_KEY, None) or idempotency_key
        admitted, problem = admit_exact_arguments(
            with_idempotency_argument(authored, input_schema=route.input_schema, key=key),
            tool=route.tool_id,
            input_schema=route.input_schema,
        )
        return await route.run(admitted, problem=problem, idempotency_key=key)

    def _route(self, name: str) -> ToolRoute:
        route = self._routes.get(name)
        if route is None:
            raise tool_not_allowed_error(name, self._routes)
        return route
