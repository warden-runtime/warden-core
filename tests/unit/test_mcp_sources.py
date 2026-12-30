"""MCP source transports: headers, environment, connections, pagination."""

import sys
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock, MagicMock

import pytest
from workers.gateway.sources import (
    _env_names_from_docker_args,
    _resolve_http_headers,
    _resolve_stdio_subprocess_env,
    _terminate_stdio_process_if_running,
    connect_to_source,
    list_resources_paginated,
    list_tools_paginated,
)


def test_resolve_http_headers_returns_none_when_missing_or_empty():
    assert _resolve_http_headers({}) is None
    assert _resolve_http_headers({"headers": {}}) is None


def test_resolve_http_headers_coerces_string_values():
    headers = _resolve_http_headers({"headers": {"Authorization": "Bearer abc", "X-Custom": "1"}})
    assert headers == {"Authorization": "Bearer abc", "X-Custom": "1"}


def test_resolve_http_headers_interpolates_env_prefix_placeholder(monkeypatch):
    monkeypatch.setenv("COMPANY_MCP_TOKEN", "secret-token")
    headers = _resolve_http_headers(
        {"headers": {"Authorization": "Bearer ${ENV:COMPANY_MCP_TOKEN}"}}
    )
    assert headers == {"Authorization": "Bearer secret-token"}


def test_resolve_http_headers_interpolates_bare_env_placeholder(monkeypatch):
    monkeypatch.setenv("GATEWAY_KEY", "gw-key")
    headers = _resolve_http_headers({"headers": {"X-Api-Key": "${GATEWAY_KEY}"}})
    assert headers == {"X-Api-Key": "gw-key"}


def test_resolve_http_headers_missing_env_substitutes_empty(monkeypatch):
    monkeypatch.delenv("MISSING_HTTP_TOKEN", raising=False)
    headers = _resolve_http_headers(
        {"headers": {"Authorization": "Bearer ${ENV:MISSING_HTTP_TOKEN}"}}
    )
    assert headers == {"Authorization": "Bearer "}


@pytest.mark.asyncio
async def test_connect_to_source_streamable_http_missing_url_returns_none():
    """connect_to_source returns None when transport is streamable_http and url is missing."""
    async with AsyncExitStack() as stack:
        result = await connect_to_source(
            source_config={"transport": "streamable_http", "name": "test"},
            stack=stack,
        )
    assert result is None


@pytest.mark.asyncio
async def test_connect_to_source_streamable_http_passes_headers_to_http_client(mocker):
    """connect_to_source forwards manifest headers to create_mcp_http_client."""
    mock_read = MagicMock()
    mock_write = MagicMock()
    mock_session = MagicMock()
    mock_session.initialize = AsyncMock()

    mock_http_client = MagicMock()
    mock_http_client.__aenter__ = AsyncMock(return_value=mock_http_client)
    mock_http_client.__aexit__ = AsyncMock(return_value=None)
    mock_create_client = mocker.patch(
        "workers.gateway.sources.create_mcp_http_client",
        return_value=mock_http_client,
    )

    mock_streams_cm = MagicMock()
    mock_streams_cm.__aenter__ = AsyncMock(return_value=(mock_read, mock_write))
    mock_streams_cm.__aexit__ = AsyncMock(return_value=None)
    mock_streamable_client = mocker.patch(
        "workers.gateway.sources.streamable_http_client",
        return_value=mock_streams_cm,
    )

    mock_session_cm = MagicMock()
    mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session_cm.__aexit__ = AsyncMock(return_value=None)
    mocker.patch("workers.gateway.sources.ClientSession", return_value=mock_session_cm)

    source_config = {
        "name": "hosted-mcp",
        "transport": "streamable_http",
        "url": "http://mcp.example/mcp",
        "headers": {"Authorization": "Bearer test-token"},
    }

    async with AsyncExitStack() as stack:
        await connect_to_source(source_config, stack)

    assert mock_create_client.call_args.kwargs["headers"] == {"Authorization": "Bearer test-token"}
    mock_streamable_client.assert_called_once_with(
        "http://mcp.example/mcp",
        http_client=mock_http_client,
    )


@pytest.mark.asyncio
async def test_connect_to_source_unknown_transport_returns_none():
    """connect_to_source returns None for unsupported transport."""
    async with AsyncExitStack() as stack:
        result = await connect_to_source(
            source_config={"transport": "grpc", "name": "test"},
            stack=stack,
        )
    assert result is None


@pytest.mark.asyncio
async def test_connect_to_source_stdio_passes_cwd_and_env_to_StdioServerParameters(mocker):
    """connect_to_source passes cwd and env from source_config to StdioServerParameters."""
    mock_read = MagicMock()
    mock_write = MagicMock()
    mock_session = MagicMock()
    mock_session.initialize = AsyncMock()

    mock_process = MagicMock()
    mock_process.returncode = None
    mock_process.terminate = MagicMock()
    mock_process.wait = AsyncMock(return_value=0)

    mock_streams_cm = MagicMock()
    mock_streams_cm.__aenter__ = AsyncMock(return_value=(mock_read, mock_write, mock_process))
    mock_streams_cm.__aexit__ = AsyncMock(return_value=None)
    mock_tracked_stdio = MagicMock(return_value=mock_streams_cm)

    # ClientSession(read, write) returns an async context manager that yields session
    mock_session_cm = MagicMock()
    mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session_cm.__aexit__ = AsyncMock(return_value=None)
    mock_client_session = MagicMock(return_value=mock_session_cm)

    mocker.patch("workers.gateway.sources._tracked_stdio_client", mock_tracked_stdio)
    mocker.patch("workers.gateway.sources.ClientSession", mock_client_session)
    mock_params_class = mocker.patch("workers.gateway.sources.StdioServerParameters")
    terminate_spy = mocker.patch(
        "workers.gateway.sources._terminate_stdio_process_if_running",
        new=AsyncMock(),
    )

    source_config = {
        "name": "stdio-server",
        "transport": "stdio",
        "command": "node",
        "args": ["/app/workspace-server/dist/index.js"],
        "cwd": "/app/workspace",
        "env": {"WORKSPACE_CLIENT_ID": "test-id"},
    }

    async with AsyncExitStack() as stack:
        await connect_to_source(source_config, stack)

    mock_params_class.assert_called_once()
    params = mock_params_class.call_args.kwargs
    assert params["command"] == "node"
    assert params["args"] == ["/app/workspace-server/dist/index.js"]
    assert params["cwd"] == "/app/workspace"
    assert params["env"]["WORKSPACE_CLIENT_ID"] == "test-id"
    terminate_spy.assert_awaited_once_with(mock_process)


@pytest.mark.asyncio
async def test_connect_to_source_starts_and_stops_a_real_stdio_server():
    """No mocks: the transport uses private MCP SDK functions that can change under us."""
    async with AsyncExitStack() as stack:
        session = await connect_to_source(
            {
                "name": "mock",
                "transport": "stdio",
                "command": sys.executable,
                "args": ["-m", "workers.fixtures.mock_mcp_server"],
                "env": {"PYTHONPATH": "."},
            },
            stack,
        )
        assert session is not None
        result = await session.call_tool("echo", arguments={"message": "hello"})
    assert [block.text for block in result.content if block.type == "text"] == ["echo: hello"]


@pytest.mark.asyncio
async def test_terminate_stdio_process_if_running_terminates_live_process():
    process = MagicMock()
    process.returncode = None
    process.terminate = MagicMock()
    process.wait = AsyncMock(return_value=0)
    await _terminate_stdio_process_if_running(process)
    process.terminate.assert_called_once()
    process.wait.assert_awaited_once()


def test_env_names_from_docker_args_collects_bare_e_flags():
    args = ["run", "-i", "--rm", "-e", "GITHUB_PERSONAL_ACCESS_TOKEN", "-e", "FOO=bar", "image"]
    assert _env_names_from_docker_args(args) == ["GITHUB_PERSONAL_ACCESS_TOKEN"]


def test_resolve_stdio_subprocess_env_inherits_docker_e_from_os_environ(mocker):
    mocker.patch.dict(
        "os.environ",
        {"GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_test", "PATH": "/usr/bin"},
        clear=False,
    )
    env = _resolve_stdio_subprocess_env(
        {
            "args": [
                "run",
                "-e",
                "GITHUB_PERSONAL_ACCESS_TOKEN",
                "ghcr.io/github/github-mcp-server",
            ],
        }
    )
    assert env["GITHUB_PERSONAL_ACCESS_TOKEN"] == "ghp_test"
    assert "PATH" in env


def test_missing_stdio_env_vars_detects_unset_pat(mocker):
    mocker.patch.dict("os.environ", {}, clear=True)
    source = {
        "args": ["run", "-e", "GITHUB_PERSONAL_ACCESS_TOKEN", "ghcr.io/github/github-mcp-server"],
        "env_inherit": ["GITHUB_PERSONAL_ACCESS_TOKEN"],
    }
    from workers.gateway.sources import _missing_stdio_env_vars

    assert _missing_stdio_env_vars(source) == ["GITHUB_PERSONAL_ACCESS_TOKEN"]


@pytest.mark.asyncio
async def test_connect_stdio_source_fails_fast_when_pat_missing(mocker):
    mocker.patch.dict("os.environ", {}, clear=True)
    from workers.gateway.sources import _connect_stdio_source

    source = {
        "command": "docker",
        "args": ["run", "-e", "GITHUB_PERSONAL_ACCESS_TOKEN", "ghcr.io/github/github-mcp-server"],
        "env_inherit": ["GITHUB_PERSONAL_ACCESS_TOKEN"],
    }
    with pytest.raises(RuntimeError, match="GITHUB_PERSONAL_ACCESS_TOKEN"):
        async with AsyncExitStack() as stack:
            await _connect_stdio_source(source_config=source, stack=stack)


@pytest.mark.asyncio
async def test_list_resources_paginated_consumes_cursor_and_respects_max_pages():
    from mcp.types import PaginatedRequestParams

    page1 = MagicMock(resources=[MagicMock(uri="file:///a")], next_cursor="n1")
    page2 = MagicMock(resources=[MagicMock(uri="file:///b")], next_cursor="n2")
    page3 = MagicMock(resources=[MagicMock(uri="file:///c")], next_cursor=None)
    session = MagicMock()
    session.list_resources = AsyncMock(side_effect=[page1, page2, page3])
    resources = await list_resources_paginated(session, timeout_s=1, max_pages=2, max_items=10)
    assert resources == ["file:///a", "file:///b"]
    assert session.list_resources.await_count == 2
    session.list_resources.assert_any_await(params=PaginatedRequestParams(cursor="n1"))


@pytest.mark.asyncio
async def test_list_tools_paginated_consumes_cursor_and_respects_max_pages():
    from mcp.types import PaginatedRequestParams, Tool

    page1 = MagicMock(
        tools=[Tool(name="a", description="", input_schema={"type": "object"})], next_cursor="n1"
    )
    page2 = MagicMock(
        tools=[Tool(name="b", description="", input_schema={"type": "object"})], next_cursor="n2"
    )
    page3 = MagicMock(
        tools=[Tool(name="c", description="", input_schema={"type": "object"})], next_cursor=None
    )
    session = MagicMock()
    session.list_tools = AsyncMock(side_effect=[page1, page2, page3])
    tools = await list_tools_paginated(session, timeout_s=1, max_pages=2, max_items=10)
    assert [tool.name for tool in tools] == ["a", "b"]
    assert session.list_tools.await_count == 2
    session.list_tools.assert_any_await(params=PaginatedRequestParams(cursor="n1"))
