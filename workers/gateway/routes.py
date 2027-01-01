"""Governed routes: what the gateway runs when an allowed tool name is called."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import jsonschema
from common.agent_adapter import ExecutionStepError
from common.compensation_context import WARDEN_TOOL_IDEMPOTENCY_KEY
from common.error_codes import ErrorCode
from common.governance import validate_tool_output
from common.llm import ToolDefinition
from common.plugins.registry import get_registry
from common.utils import format_exception_chain
from workers.gateway.arguments import ToolArgumentsRejected, agent_facing_schema
from workers.resource_runtime import normalize_resource_content

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from mcp import ClientSession
    from mcp.types import Tool as McpTool
    from workers.gateway.arguments import ArgumentProblem
    from workers.gateway.hooks import HookContext

logger = logging.getLogger(__name__)


class CallPermit(Protocol):
    """Returns once a call may be sent, with that recorded."""

    async def __call__(self, *, may_repeat: bool) -> None: ...


# MCP request ``_meta`` key. Sent on every keyed call, whether or not the tool declares
# a ``warden_idempotency_key`` argument.
IDEMPOTENCY_META_KEY = "org.warden-runtime/idempotency-key"


@dataclass(frozen=True)
class ToolResult:
    """Outcome of a call that reached the tool."""

    tool: str
    text: str
    is_error: bool = False


class ToolRoute(Protocol):
    """One callable entry on the step's allowlist."""

    @property
    def definition(self) -> ToolDefinition: ...

    @property
    def tool_id(self) -> str:
        """Original MCP id, as used by policy, facts, and hooks."""
        ...

    @property
    def input_schema(self) -> dict[str, Any]:
        """Full schema that calls are checked against."""
        ...

    async def run(
        self,
        arguments: dict[str, Any],
        *,
        problem: ArgumentProblem | None,
        idempotency_key: str | None,
        permit: CallPermit,
        may_repeat: bool,
    ) -> ToolResult: ...


def raise_argument_problem(tool: str, problem: ArgumentProblem) -> None:
    rejected = ToolArgumentsRejected(tool=tool, reason=problem.reason)
    if problem.caller_can_fix:
        raise rejected
    raise ExecutionStepError(
        str(rejected),
        tool=tool,
        code=ErrorCode.TOOL_BIND_INVALID,
        error_details=rejected.error_details,
    )


@dataclass(frozen=True)
class VirtualRoute:
    """Tool served by Warden itself (``read_resource``, ``load_skill``)."""

    definition: ToolDefinition
    handler: Callable[[dict[str, Any]], Awaitable[str]]

    @property
    def tool_id(self) -> str:
        return self.definition.name

    @property
    def input_schema(self) -> dict[str, Any]:
        return self.definition.input_schema

    async def run(
        self,
        arguments: dict[str, Any],
        *,
        problem: ArgumentProblem | None,
        idempotency_key: str | None,
        permit: CallPermit,
        may_repeat: bool,
    ) -> ToolResult:
        del idempotency_key, permit, may_repeat
        if problem is not None:
            raise_argument_problem(self.tool_id, problem)
        return ToolResult(tool=self.tool_id, text=await self.handler(arguments))


@dataclass(frozen=True)
class McpRoute:
    """Tool on a connected MCP server."""

    definition: ToolDefinition
    tool_id: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    safe_to_repeat: bool
    session: ClientSession
    hooks: HookContext

    @classmethod
    def build(
        cls,
        mcp_tool: McpTool,
        *,
        name: str,
        input_schema: dict[str, Any],
        hidden: set[str],
        output_schema: dict[str, Any] | None,
        session: ClientSession,
        hooks: HookContext,
    ) -> McpRoute:
        return cls(
            definition=ToolDefinition(
                name=name,
                description=mcp_tool.description or "",
                input_schema=agent_facing_schema(input_schema, hidden),
            ),
            tool_id=mcp_tool.name,
            input_schema=input_schema,
            output_schema=output_schema,
            safe_to_repeat=_safe_to_repeat(mcp_tool, input_schema),
            session=session,
            hooks=hooks,
        )

    async def run(
        self,
        arguments: dict[str, Any],
        *,
        problem: ArgumentProblem | None,
        idempotency_key: str | None,
        permit: CallPermit,
        may_repeat: bool,
    ) -> ToolResult:
        if self.hooks.scope is not None:
            await get_registry().tools.on_call_requested(
                tool_name=self.tool_id, arguments=arguments, **self.hooks.kwargs
            )
        await self._report_input(problem)
        await permit(may_repeat=may_repeat or self.safe_to_repeat)
        result = await self._execute(arguments, idempotency_key)
        if not result.is_error:
            await self._check_output(result.text)
        return result

    async def _report_input(self, problem: ArgumentProblem | None) -> None:
        hooks = get_registry().tools
        if problem is None:
            if self.hooks.scope is not None:
                await hooks.on_input_validation_passed(tool_name=self.tool_id, **self.hooks.kwargs)
            return
        if self.hooks.scope is not None:
            await hooks.on_input_validation_failed(
                tool_name=self.tool_id, error_message=problem.reason, **self.hooks.kwargs
            )
        raise_argument_problem(self.tool_id, problem)

    async def _execute(self, arguments: dict[str, Any], idempotency_key: str | None) -> ToolResult:
        hooks = get_registry().tools
        try:
            result = await self._call_session(arguments, idempotency_key)
        except Exception as exc:
            logger.exception("Error executing %s: %s", self.tool_id, exc)
            if self.hooks.scope is not None:
                await hooks.on_execution_failed(
                    tool_name=self.tool_id,
                    error_message=format_exception_chain(exc),
                    **self.hooks.kwargs,
                )
            raise
        if self.hooks.scope is not None:
            await hooks.on_execution_completed(
                tool_name=self.tool_id, output=result.text, **self.hooks.kwargs
            )
        return result

    async def _call_session(
        self, arguments: dict[str, Any], idempotency_key: str | None
    ) -> ToolResult:
        meta: Any = {IDEMPOTENCY_META_KEY: idempotency_key} if idempotency_key else None
        logger.info("Calling MCP tool %s with %s", self.tool_id, arguments)
        response: Any = await self.session.call_tool(self.tool_id, arguments=arguments, meta=meta)
        text = _result_text(response)
        if not response.is_error:
            return ToolResult(tool=self.tool_id, text=text)
        detail = text if text.strip() else "tool returned isError with no text content"
        return ToolResult(tool=self.tool_id, text=f"Error: {detail}", is_error=True)

    async def _check_output(self, text: str) -> None:
        if not self.output_schema or not text.strip():
            return
        hooks = get_registry().tools
        try:
            validate_tool_output(text, self.output_schema, self.tool_id)
        except jsonschema.ValidationError as exc:
            if self.hooks.scope is not None:
                await hooks.on_output_validation_failed(
                    tool_name=self.tool_id, error_message=str(exc), **self.hooks.kwargs
                )
            raise
        if self.hooks.scope is not None:
            await hooks.on_output_validation_passed(tool_name=self.tool_id, **self.hooks.kwargs)


def _safe_to_repeat(mcp_tool: McpTool, input_schema: dict[str, Any]) -> bool:
    """Whether the tool says that the same call, sent twice, has the effect of one."""
    if WARDEN_TOOL_IDEMPOTENCY_KEY in (input_schema.get("properties") or {}):
        return True
    hints = mcp_tool.annotations
    return hints is not None and bool(hints.idempotent_hint or hints.read_only_hint)


def with_idempotency_argument(
    arguments: dict[str, Any], *, input_schema: dict[str, Any], key: str | None
) -> dict[str, Any]:
    """Also pass the key as an argument when the tool declares one."""
    declared = input_schema.get("properties") or {}
    if key is None or WARDEN_TOOL_IDEMPOTENCY_KEY not in declared:
        return arguments
    return {**arguments, WARDEN_TOOL_IDEMPOTENCY_KEY: key}


def _result_text(response: Any) -> str:
    """Everything the tool returned, as text; what cannot be shown is named, never dropped."""
    if not response.content and response.structured_content is not None:
        return json.dumps(response.structured_content, ensure_ascii=False)
    return "\n".join(_block_text(block) for block in response.content)


def _block_text(block: Any) -> str:
    if block.type == "text":
        return block.text
    if block.type == "resource":
        return normalize_resource_content([block.resource])[0]
    if block.type == "resource_link":
        return f"[Resource link: {block.uri}]"
    return f"[{block.type.capitalize()}: {block.mime_type}]"
