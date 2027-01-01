"""The ``read_resource`` tool: allowlisted MCP resource reads."""

from __future__ import annotations

import logging
from asyncio import wait_for
from typing import TYPE_CHECKING, Any

from common.agent_adapter import ExecutionStepError
from common.error_codes import ErrorCode
from common.llm import ToolDefinition
from common.plugins.registry import get_registry
from common.utils import format_exception_chain
from workers.gateway.routes import VirtualRoute
from workers.gateway.sources import MCP_CALL_TIMEOUT_S
from workers.resource_runtime import (
    READ_RESOURCE_TOOL_NAME,
    ResourceAllowlist,
    normalize_resource_content,
    validate_and_bind_resource_uri,
)

if TYPE_CHECKING:
    from mcp import ClientSession
    from workers.gateway.hooks import HookContext

logger = logging.getLogger(__name__)


async def _read_from_sessions(
    *,
    uri: str,
    sessions: list[tuple[str | None, ClientSession]],
    hooks: HookContext,
) -> str:
    if hooks.scope is not None:
        await get_registry().tools.on_resource_read_requested(resource_uri=uri, **hooks.kwargs)

    failures: list[dict[str, Any]] = []
    for source_name, session in sessions:
        try:
            result: Any = await wait_for(session.read_resource(uri), timeout=MCP_CALL_TIMEOUT_S)
            text, meta = normalize_resource_content(list(result.contents))
        except Exception as exc:
            error = format_exception_chain(exc)
            failures.append({"name": source_name, "error": error})
            logger.warning(
                "read_resource failed for %s via source %s: %s", uri, source_name or "?", error
            )
            continue
        if hooks.scope is not None:
            await get_registry().tools.on_resource_read_completed(
                resource_uri=uri, content_meta=meta, source_name=source_name, **hooks.kwargs
            )
        return text

    error = failures[-1]["error"] if failures else "resource not found on any MCP source"
    if hooks.scope is not None:
        await get_registry().tools.on_resource_read_failed(
            resource_uri=uri, error_message=error, **hooks.kwargs
        )
    raise ExecutionStepError(
        f"MCP resource read failed for {uri!r}: {error}",
        code=ErrorCode.RESOURCE_READ_FAILED,
        error_details={
            "resource_uri": uri,
            "error": error,
            "source_failures": failures,
        },
    )


def read_resource_route(
    *,
    allowlist: ResourceAllowlist,
    sessions: list[tuple[str | None, ClientSession]],
    saga_vars: dict[str, Any],
    hooks: HookContext,
) -> VirtualRoute:
    async def _read(arguments: dict[str, Any]) -> str:
        uri = str(arguments["uri"]).strip()
        template = allowlist.assert_allowed(uri)
        try:
            validate_and_bind_resource_uri(template, uri, saga_vars)
        except ExecutionStepError as exc:
            if hooks.scope is not None:
                await get_registry().tools.on_resource_read_failed(
                    resource_uri=uri, error_message=str(exc), **hooks.kwargs
                )
            raise
        return await _read_from_sessions(uri=uri, sessions=sessions, hooks=hooks)

    return VirtualRoute(
        definition=ToolDefinition(
            name=READ_RESOURCE_TOOL_NAME,
            description=(
                "Read an MCP resource by URI. Only URIs allowed for this step may be read."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "uri": {"type": "string", "description": "Full MCP resource URI to read."}
                },
                "required": ["uri"],
            },
        ),
        handler=_read,
    )
