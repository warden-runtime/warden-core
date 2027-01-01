"""``ToolGateway``: one step's governed access to tools."""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any

from common.agent_adapter import ExecutionStepError
from common.compensation_context import WARDEN_TOOL_IDEMPOTENCY_KEY
from common.error_codes import ErrorCode
from common.plugins.registry import get_registry
from common.skills import LOAD_SKILL_TOOL_NAME
from common.utils import unwrap_execution_step_error
from workers.gateway.arguments import admit_exact_arguments, admit_model_arguments
from workers.gateway.discovery import discover_routes
from workers.gateway.hooks import HookContext
from workers.gateway.routes import (
    CallPermit,
    ToolResult,
    ToolRoute,
    VirtualRoute,
    with_idempotency_argument,
)
from workers.gateway.skills import load_skill_route, resolve_skills_for_step
from workers.tool_refusal import ToolCallRefused

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Sequence

    from common.llm import ToolDefinition
    from common.resource_specs import ResourceSpec
    from common.schemas.worker import WorkerBlueprint
    from workers.claimed_run import HeldClaim

SUBMIT_TOOL_NAME = "_submit"
_RESERVED_NAMES = (SUBMIT_TOOL_NAME, LOAD_SKILL_TOOL_NAME)


class ToolNotAllowed(ToolCallRefused):
    """The step's allowlist does not include the tool."""

    def __init__(self, name: str, allowed: Iterable[str]) -> None:
        names = sorted(allowed)
        message = f"Tool {name!r} not in allowlist. Allowed: {', '.join(names) or '(none)'}."
        super().__init__(
            message,
            code=ErrorCode.TOOL_NOT_ALLOWED,
            tool=name,
            error_details={"disallowed_tools": [name], "allowed_tools": names},
        )


async def _allow_call(*, may_repeat: bool) -> None:
    """Permit for a gateway that runs outside a claimed command."""
    del may_repeat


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
                code=ErrorCode.RESERVED_TOOL_NAME,
                tool=spec["name"],
            )


class ToolGateway:
    """Everything a step may call, and the only way to call it.

    Every call goes through the same checks whoever makes it: allowlist, saga-bound
    arguments, the tool's own schema, hooks, idempotency key, output schema. A call leaves
    only after it is recorded on the step, which fails once the step is closed or another
    worker owns it.
    """

    def __init__(
        self,
        routes: Iterable[ToolRoute],
        *,
        bound_arguments: dict[str, Any] | None = None,
        skills: list[dict[str, str]] | None = None,
        hooks: HookContext | None = None,
        claim: HeldClaim | None = None,
    ) -> None:
        self._routes = {route.definition.name: route for route in routes}
        self._bound = dict(bound_arguments or {})
        self.skills = skills or []
        self._hooks = hooks or HookContext()
        self._permit: CallPermit = claim.permit_call if claim is not None else _allow_call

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
            context: Worker injection context (scope, ``claim``, ``saga_vars``,
                ``skills_definition``).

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
        hooks = HookContext.from_injection(ctx)
        async with _mcp_connections() as stack:
            routes = await discover_routes(
                worker_definition=worker_definition,
                tool_specs=effective_specs,
                resource_specs=resource_specs,
                hidden_arguments=set(bound),
                saga_vars=ctx.get("saga_vars") or {},
                hooks=hooks,
                stack=stack,
            )
            if skill_docs:
                routes.append(load_skill_route(skill_docs))
            yield cls(
                routes,
                bound_arguments=bound,
                skills=[{"name": d["name"], "description": d["description"]} for d in skill_docs],
                hooks=hooks,
                claim=ctx.get("claim"),
            )

    @property
    def tools(self) -> list[ToolDefinition]:
        """Tools as the agent should see them: provider-safe names, bound arguments hidden."""
        return [route.definition for route in self._routes.values()]

    def tool_id(self, name: str) -> str:
        """Original MCP id for an agent-facing tool name."""
        route = self._routes.get(name)
        return route.tool_id if route is not None else name

    def is_virtual(self, name: str) -> bool:
        """True when Warden answers the call itself, without reaching a tool."""
        return isinstance(self._routes.get(name), VirtualRoute)

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """Run a model-authored call.

        Raises:
            ToolCallRefused: Nothing was called; the model can read why and do something else.
            ExecutionStepError: The step itself is at fault, for example saga-bound
                arguments that do not fit the tool.
            Exception: The call was attempted and failed; the tool may have acted.
        """
        route = await self._admit(name, arguments)
        admitted, problem = admit_model_arguments(
            arguments, tool=route.tool_id, input_schema=route.input_schema, bound=self._bound
        )
        # An agent makes many calls: a redelivered step starts over, whatever it sent before.
        return await route.run(
            admitted, problem=problem, idempotency_key=None, permit=self._permit, may_repeat=True
        )

    async def call_exact(
        self, name: str, arguments: dict[str, Any], *, idempotency_key: str | None
    ) -> ToolResult:
        """Run a saga-authored call: no repair, so the tool gets what policy and review saw.

        A ``warden_idempotency_key`` in ``arguments`` replaces ``idempotency_key``.
        """
        route = await self._admit(name, arguments)
        authored = dict(arguments)
        key = authored.pop(WARDEN_TOOL_IDEMPOTENCY_KEY, None) or idempotency_key
        admitted, problem = admit_exact_arguments(
            with_idempotency_argument(authored, input_schema=route.input_schema, key=key),
            tool=route.tool_id,
            input_schema=route.input_schema,
        )
        return await route.run(
            admitted, problem=problem, idempotency_key=key, permit=self._permit, may_repeat=False
        )

    async def _admit(self, name: str, arguments: dict[str, Any]) -> ToolRoute:
        route = self._routes.get(name)
        if route is None:
            refusal = ToolNotAllowed(name, self._routes)
            await self._report_refusal(name, arguments, refusal)
            raise refusal
        return route

    async def _report_refusal(
        self, name: str, arguments: dict[str, Any], refusal: ToolNotAllowed
    ) -> None:
        if self._hooks.scope is None:
            return
        hooks = get_registry().tools
        await hooks.on_call_requested(tool_name=name, arguments=arguments, **self._hooks.kwargs)
        await hooks.on_input_validation_failed(
            tool_name=name, error_message=str(refusal), **self._hooks.kwargs
        )
