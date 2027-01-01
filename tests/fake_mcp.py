"""In-memory MCP servers, so gateway tests exercise a real MCP client and wire format."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import anyio
from mcp import ClientSession
from mcp import types as mcp_types
from mcp.server import Server
from mcp.shared.memory import create_client_server_memory_streams
from workers.gateway import ToolGateway
from workers.gateway.hooks import HookContext
from workers.gateway.routes import McpRoute

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from contextlib import AsyncExitStack

    import pytest

NO_ARGUMENTS: dict[str, Any] = {"type": "object", "properties": {}}


@dataclass(frozen=True)
class FakeCall:
    """One ``tools/call`` request exactly as the server received it."""

    tool: str
    arguments: dict[str, Any]
    meta: dict[str, Any]


@dataclass(frozen=True)
class FakeTool:
    name: str
    schema: dict[str, Any] = field(default_factory=lambda: dict(NO_ARGUMENTS))
    reply: str | Callable[[dict[str, Any]], str] = '{"ok": true}'
    is_error: bool = False
    result: mcp_types.CallToolResult | None = None  # instead of ``reply``
    description: str = "A fake tool."
    annotations: mcp_types.ToolAnnotations | None = None


@dataclass
class FakeMcpServer:
    tools: list[FakeTool] = field(default_factory=list)
    resources: dict[str, str] = field(default_factory=dict)
    calls: list[FakeCall] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)

    async def _list_tools(self, _ctx: Any, _params: Any) -> mcp_types.ListToolsResult:
        return mcp_types.ListToolsResult(
            tools=[
                mcp_types.Tool(
                    name=t.name,
                    description=t.description,
                    input_schema=t.schema,
                    annotations=t.annotations,
                )
                for t in self.tools
            ]
        )

    async def _call_tool(
        self, _ctx: Any, params: mcp_types.CallToolRequestParams
    ) -> mcp_types.CallToolResult:
        arguments = params.arguments or {}
        self.calls.append(FakeCall(params.name, arguments, dict(params.meta or {})))
        tool = next(t for t in self.tools if t.name == params.name)
        if tool.result is not None:
            return tool.result
        text = tool.reply if isinstance(tool.reply, str) else tool.reply(arguments)
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text=text)], is_error=tool.is_error
        )

    async def _list_resources(self, _ctx: Any, _params: Any) -> mcp_types.ListResourcesResult:
        return mcp_types.ListResourcesResult(
            resources=[mcp_types.Resource(uri=uri, name=uri) for uri in self.resources]
        )

    async def _read_resource(
        self, _ctx: Any, params: mcp_types.ReadResourceRequestParams
    ) -> mcp_types.ReadResourceResult:
        uri = str(params.uri)
        self.reads.append(uri)
        return mcp_types.ReadResourceResult(
            contents=[mcp_types.TextResourceContents(uri=uri, text=self.resources[uri])]
        )

    @asynccontextmanager
    async def session(self) -> AsyncIterator[ClientSession]:
        server: Server[Any] = Server(
            "fake",
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
            on_list_resources=self._list_resources,
            on_read_resource=self._read_resource,
        )
        async with (
            create_client_server_memory_streams() as (client, remote),
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(server.run, *remote, server.create_initialization_options())
            async with ClientSession(*client) as session:
                await session.initialize()
                yield session
            tasks.cancel_scope.cancel()


def install_servers(
    monkeypatch: pytest.MonkeyPatch, **servers: FakeMcpServer | Exception
) -> SimpleNamespace:
    """Serve ``servers`` by source name, and return a worker definition that lists them."""

    async def _connect(source: dict[str, Any], stack: AsyncExitStack) -> ClientSession:
        server = servers[source["name"]]
        if isinstance(server, Exception):
            raise server
        return await stack.enter_async_context(server.session())

    monkeypatch.setattr("workers.gateway.sources.connect_to_source", _connect)
    return SimpleNamespace(
        name="test-worker",
        version="1.0.0",
        adapter="builtin",
        provider="openai",
        model_name="gpt-4o",
        system_prompt="You are helpful.",
        temperature=0.0,
        tool_sources=[{"name": name} for name in servers],
    )


def gateway_for(*tools: Any, bound: dict[str, Any] | None = None) -> ToolGateway:
    """Gateway over mocks exposing ``name`` and ``ainvoke(arguments) -> str``; any arguments pass."""

    def _route(tool: Any) -> McpRoute:
        async def _call_tool(_name: str, *, arguments: dict[str, Any], meta: Any) -> Any:
            del meta
            text = await tool.ainvoke(arguments)
            return SimpleNamespace(
                content=[mcp_types.TextContent(type="text", text=text)], is_error=False
            )

        return McpRoute.build(
            mcp_types.Tool(name=tool.name, input_schema={"type": "object"}),
            name=tool.name,
            input_schema={"type": "object"},
            hidden=set(),
            output_schema=None,
            session=SimpleNamespace(call_tool=_call_tool),  # type: ignore[arg-type]
            hooks=HookContext(),
        )

    return ToolGateway([_route(tool) for tool in tools], bound_arguments=bound)
