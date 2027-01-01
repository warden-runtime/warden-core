"""Connect a step to its MCP sources and build routes for the tools it may call."""

from __future__ import annotations

import json
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from common.agent_adapter import ExecutionStepError
from common.compensation_context import WARDEN_TOOL_IDEMPOTENCY_KEY
from common.error_codes import ErrorCode
from common.plugins.registry import get_registry
from common.utils import format_exception_chain
from workers.gateway import sources
from workers.gateway.arguments import as_object_schema, check_tool_schema
from workers.gateway.resources import read_resource_route
from workers.gateway.routes import McpRoute, ToolRoute
from workers.resource_runtime import (
    READ_RESOURCE_TOOL_NAME,
    ResourceAllowlist,
    compile_resource_allowlist,
)
from workers.tool_names import (
    allocate_unique_sanitized_name,
    allowlist_entry_satisfied,
    matching_allowlist_entry,
)

if TYPE_CHECKING:
    from common.resource_specs import ResourceSpec
    from common.schemas.worker import WorkerBlueprint
    from mcp import ClientSession
    from mcp.types import Tool as McpTool
    from workers.gateway.hooks import HookContext

logger = logging.getLogger(__name__)


@dataclass
class Discovery:
    """Accumulates routes while the step's MCP sources are connected one by one."""

    tool_specs: list[dict[str, Any]]
    hidden_arguments: set[str]
    hooks: HookContext
    allowlist: ResourceAllowlist | None
    routes: list[ToolRoute] = field(default_factory=list)
    sessions: list[tuple[str | None, ClientSession]] = field(default_factory=list)
    source_failures: list[dict[str, Any]] = field(default_factory=list)
    resource_coverage: dict[str | None, bool] = field(default_factory=dict)
    _loaded_ids: set[str] = field(default_factory=set)
    _used_names: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self._specs = {str(spec["name"]): spec for spec in self.tool_specs if spec.get("name")}
        if self.allowlist is not None:
            self._used_names.add(READ_RESOURCE_TOOL_NAME)

    async def add_source(self, source: dict[str, Any], stack: AsyncExitStack) -> None:
        """Connect one source. A source that fails is recorded so others can still serve tools."""
        name = source.get("name")
        try:
            # A stack of its own: a broken connection cancels this task until it is closed.
            async with AsyncExitStack() as connection:
                session = await sources.connect_to_source(source, connection)
                if session is None:
                    await self._record_failure(source, "connect_skipped_or_unsupported", "skipped")
                    return
                covers_resources = self.allowlist is not None and await self._covers_resources(
                    session, name
                )
                tools = await self._list_tools(session, source)
                stack.push_async_exit(connection.pop_all())
        except ExecutionStepError:
            raise
        except Exception as exc:
            await self._skip(source, exc)
            return
        self.sessions.append((name, session))
        if self.allowlist is not None:
            self.resource_coverage[name] = covers_resources
        if tools is not None:
            await self._report_source(source, outcome="connected")
            await self._add_tools(tools, session, name)

    async def _list_tools(
        self, session: ClientSession, source: dict[str, Any]
    ) -> list[McpTool] | None:
        """The source's tools. None when it cannot list any; it may still serve resources."""
        try:
            return await sources.list_tools_paginated(
                session,
                timeout_s=sources.MCP_CALL_TIMEOUT_S,
                max_pages=sources.MCP_LIST_MAX_PAGES,
                max_items=sources.MCP_LIST_MAX_ITEMS,
            )
        except Exception as exc:
            await self._skip(source, exc)
            return None

    async def _skip(self, source: dict[str, Any], exc: Exception) -> None:
        detail = format_exception_chain(exc)
        logger.info("Skipping MCP source %s: %s", source.get("name") or source.get("url"), detail)
        await self._record_failure(source, detail, "failed")

    async def _add_tools(
        self, tools: list[McpTool], session: ClientSession, source_name: str | None
    ) -> None:
        for mcp_tool in tools:
            entry = matching_allowlist_entry(mcp_tool.name, list(self._specs))
            if entry is None or mcp_tool.name in self._loaded_ids:
                continue
            if self.hooks.scope is not None:
                await get_registry().tools.on_discovered(
                    tool_name=mcp_tool.name, source_name=source_name, **self.hooks.kwargs
                )
            self._add_tool(mcp_tool, spec=self._specs[entry], session=session)

    def _add_tool(self, mcp_tool: McpTool, *, spec: dict[str, Any], session: ClientSession) -> None:
        input_schema = as_object_schema(mcp_tool.input_schema)
        check_tool_schema(mcp_tool.name, input_schema)
        route = McpRoute.build(
            mcp_tool,
            name=allocate_unique_sanitized_name(mcp_tool.name, self._used_names),
            input_schema=input_schema,
            hidden=self.hidden_arguments | {WARDEN_TOOL_IDEMPOTENCY_KEY},
            output_schema=spec.get("output_schema"),
            session=session,
            hooks=self.hooks,
        )
        self.routes.append(route)
        self._loaded_ids.add(mcp_tool.name)

    async def _covers_resources(self, session: ClientSession, source_name: str | None) -> bool:
        """False only when the source lists resources and none of them match the allowlist."""
        try:
            uris = await sources.list_resources_paginated(
                session,
                timeout_s=sources.MCP_CALL_TIMEOUT_S,
                max_pages=sources.MCP_LIST_MAX_PAGES,
                max_items=sources.MCP_LIST_MAX_ITEMS,
            )
        except Exception as exc:
            logger.warning("MCP source %s list_resources failed: %s", source_name or "?", exc)
            return True
        patterns = self.allowlist.patterns if self.allowlist is not None else ()
        return not uris or any(p.regex.fullmatch(uri) for p in patterns for uri in uris)

    async def finish(self) -> None:
        """Fail the step unless every allowlist entry can be served."""
        missing = [
            name for name in self._specs if not allowlist_entry_satisfied(name, self._loaded_ids)
        ]
        if self.hooks.scope is not None:
            await get_registry().tools.on_loaded(
                tool_name="",
                tool_names=sorted(self._loaded_ids),
                missing_tool_names=missing,
                **self.hooks.kwargs,
            )
        if missing:
            await self._raise_missing(missing)
        if self.allowlist is not None:
            await self._require_resource_source(self.allowlist)

    async def _require_resource_source(self, allowlist: ResourceAllowlist) -> None:
        details = {"resource_uris": allowlist.templates, "source_failures": self.source_failures}
        if not self.sessions:
            raise ExecutionStepError(
                "MCP resource reads require at least one connected MCP source.",
                code=ErrorCode.MCP_SOURCES_REQUIRED,
                error_details=details,
            )
        if not any(self.resource_coverage.values()):
            raise ExecutionStepError(
                "No connected MCP source can satisfy required resource allowlist.",
                code=ErrorCode.RESOURCE_REQUIRED_SOURCE_UNAVAILABLE,
                error_details={
                    "source_resource_coverage": self.resource_coverage,
                    **details,
                },
            )
        if self.hooks.scope is not None:
            await get_registry().tools.on_resource_allowlist_loaded(
                resource_uris=allowlist.templates,
                resource_count=len(allowlist.templates),
                **self.hooks.kwargs,
            )

    async def _raise_missing(self, missing: list[str]) -> None:
        if self.hooks.scope is not None:
            await get_registry().tools.on_load_failed(
                tool_name=missing[0],
                error_message="MCP_UNAVAILABLE",
                missing_tool_names=missing,
                **self.hooks.kwargs,
            )
        message = _missing_tools_message(missing, self.source_failures)
        raise ExecutionStepError(
            message,
            code=ErrorCode.MCP_UNAVAILABLE,
            error_details={
                "missing_tools": missing,
                "source_failures": self.source_failures,
            },
        )

    async def _record_failure(self, source: dict[str, Any], error: str, outcome: str) -> None:
        await self._report_source(source, outcome=outcome, error=error)
        self.source_failures.append(
            {"name": source.get("name"), "url": source.get("url"), "error": error}
        )

    async def _report_source(
        self, source: dict[str, Any], *, outcome: str, error: str | None = None
    ) -> None:
        if self.hooks.scope is None:
            return
        await get_registry().tools.on_mcp_source_attempted(
            source=source.get("name") or "",
            source_name=source.get("name"),
            source_url=source.get("url"),
            outcome=outcome,
            error=error,
            **self.hooks.kwargs,
        )


def _missing_tools_message(missing: list[str], failures: list[dict[str, Any]]) -> str:
    if not failures:
        return (
            "Required MCP tool(s) could not be loaded (server unreachable or tool not listed): "
            + ", ".join(missing)
        )
    source = failures[0].get("name")
    prefix = f"MCP source {source!r} failed" if source else "MCP source failed"
    return f"{prefix}: {failures[0]['error']}"


def _source_configs(worker_definition: WorkerBlueprint) -> list[dict[str, Any]]:
    return [
        source
        if isinstance(source, dict)
        else json.loads(source.model_dump_json(by_alias=True, exclude_none=True))
        for source in worker_definition.tool_sources
    ]


async def discover_routes(
    *,
    worker_definition: WorkerBlueprint,
    tool_specs: list[dict[str, Any]],
    resource_specs: list[ResourceSpec] | None,
    hidden_arguments: set[str],
    saga_vars: dict[str, Any],
    hooks: HookContext,
    stack: AsyncExitStack,
) -> list[ToolRoute]:
    """Connect the worker's sources (closed with ``stack``) and return the step's routes."""
    allowlist = compile_resource_allowlist(resource_specs)
    discovery = Discovery(
        tool_specs=tool_specs,
        hidden_arguments=hidden_arguments,
        hooks=hooks,
        allowlist=allowlist,
    )
    for source in _source_configs(worker_definition):
        await discovery.add_source(source, stack)
    await discovery.finish()
    if allowlist is not None:
        discovery.routes.append(
            read_resource_route(
                allowlist=allowlist, sessions=discovery.sessions, saga_vars=saga_vars, hooks=hooks
            )
        )
    return discovery.routes
