"""MCP source connections: transports, credentials, and paginated discovery."""

import asyncio
import contextlib
import logging
import os
import re
import sys
from asyncio import wait_for
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, cast

import anyio
import anyio.lowlevel
import httpx2
from anyio.abc import Process
from anyio.streams.text import TextReceiveStream
from mcp import ClientSession
from mcp.client.stdio import (
    PROCESS_TERMINATION_TIMEOUT,
    StdioServerParameters,
    _create_platform_compatible_process,
    _get_executable_command,
    _terminate_process_tree,
    get_default_environment,
)
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.message import SessionMessage
from mcp.types import PaginatedRequestParams, jsonrpc_message_adapter
from mcp.types import Tool as McpTool

logger = logging.getLogger(__name__)
MCP_CALL_TIMEOUT_S = float(os.getenv("WARDEN_MCP_CALL_TIMEOUT_S", "10"))
_HTTP_CONNECT_TIMEOUT_S = 30.0
MCP_LIST_MAX_PAGES = int(os.getenv("WARDEN_MCP_RESOURCE_LIST_MAX_PAGES", "5"))
MCP_LIST_MAX_ITEMS = int(os.getenv("WARDEN_MCP_RESOURCE_LIST_MAX_ITEMS", "1000"))
_HTTP_HEADER_ENV_RE = re.compile(r"\$\{(?:ENV:)?([A-Z0-9_]+)\}", re.IGNORECASE)


def _env_names_from_docker_args(args: object) -> list[str]:
    """Return bare env var names from ``docker run -e VAR`` (no ``=value``) flags."""
    if not isinstance(args, list):
        return []
    names: list[str] = []
    index = 0
    while index < len(args):
        flag = args[index]
        if flag == "-e" and index + 1 < len(args):
            value = args[index + 1]
            if isinstance(value, str) and "=" not in value:
                names.append(value)
            index += 2
            continue
        index += 1
    return names


def _stdio_env_inherit_names(source_config: dict[str, Any]) -> list[str]:
    """Unique env var names forwarded via docker ``-e VAR`` and ``env_inherit``."""
    names = _env_names_from_docker_args(source_config.get("args", []))
    extra = source_config.get("env_inherit", [])
    if isinstance(extra, list):
        names.extend(name for name in extra if isinstance(name, str))
    seen: set[str] = set()
    ordered: list[str] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


def _missing_stdio_env_vars(source_config: dict[str, Any]) -> list[str]:
    """Names required by stdio inherit config that are unset or empty on the worker."""
    resolved = _resolve_stdio_subprocess_env(source_config)
    return [
        name
        for name in _stdio_env_inherit_names(source_config)
        if not resolved.get(name, "").strip()
    ]


def _resolve_stdio_subprocess_env(source_config: dict[str, Any]) -> dict[str, str]:
    """Build stdio subprocess env: MCP defaults + docker ``-e`` inherit + explicit map."""
    env = dict(get_default_environment())
    inherit_names = _env_names_from_docker_args(source_config.get("args", []))
    extra = source_config.get("env_inherit", [])
    if isinstance(extra, list):
        inherit_names.extend(name for name in extra if isinstance(name, str))
    for name in inherit_names:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    explicit = source_config.get("env")
    if isinstance(explicit, dict):
        for key, value in explicit.items():
            if isinstance(key, str) and value is not None:
                env[key] = str(value)
    return env


def _interpolate_http_header_value(raw: str) -> str:
    """Replace ``${ENV:VAR}`` / ``${VAR}`` placeholders from the worker process env."""

    def _replace(match: re.Match[str]) -> str:
        env_name = match.group(1)
        value = os.environ.get(env_name)
        if value is None:
            logger.warning(
                "HTTP header references unset environment variable %s; substituting empty string",
                env_name,
            )
            return ""
        return value

    return _HTTP_HEADER_ENV_RE.sub(_replace, raw)


def _resolve_http_headers(source_config: dict[str, Any]) -> dict[str, str] | None:
    """Build HTTP client headers from manifest map, resolving ``${ENV:VAR}`` placeholders."""
    explicit = source_config.get("headers")
    if not isinstance(explicit, dict) or not explicit:
        return None
    headers: dict[str, str] = {}
    for key, value in explicit.items():
        if not isinstance(key, str) or value is None:
            continue
        text = str(value)
        if _HTTP_HEADER_ENV_RE.search(text):
            text = _interpolate_http_header_value(text)
        headers[key] = text
    return headers or None


def _next_page_cursor(response: Any) -> str | None:
    """Return a pagination cursor when the MCP list response exposes a non-empty string."""
    for attr in ("next_cursor", "nextCursor", "cursor"):
        value = getattr(response, attr, None)
        if isinstance(value, str) and value:
            return value
    return None


async def _list_mcp_paginated(
    fetch_page: Callable[[PaginatedRequestParams | None], Awaitable[Any]],
    *,
    items_attr: str,
    timeout_s: float,
    max_pages: int,
    max_items: int,
) -> list[Any]:
    """Fetch MCP list_* pages using v2 ``PaginatedRequestParams`` until limits or no cursor."""
    items: list[Any] = []
    cursor: str | None = None
    for _ in range(max_pages):
        params = PaginatedRequestParams(cursor=cursor) if cursor else None
        response = await wait_for(fetch_page(params), timeout=timeout_s)
        page_items = getattr(response, items_attr, [])
        items.extend(page_items)
        if len(items) >= max_items:
            return items[:max_items]
        cursor = _next_page_cursor(response)
        if not cursor:
            break
    return items


async def list_resources_paginated(
    session: ClientSession,
    *,
    timeout_s: float,
    max_pages: int,
    max_items: int,
) -> list[str]:
    resources = await _list_mcp_paginated(
        lambda params: session.list_resources(params=params),
        items_attr="resources",
        timeout_s=timeout_s,
        max_pages=max_pages,
        max_items=max_items,
    )
    return [str(resource.uri) for resource in resources]


async def list_tools_paginated(
    session: ClientSession,
    *,
    timeout_s: float,
    max_pages: int,
    max_items: int,
) -> list[McpTool]:
    tools = await _list_mcp_paginated(
        lambda params: session.list_tools(params=params),
        items_attr="tools",
        timeout_s=timeout_s,
        max_pages=max_pages,
        max_items=max_items,
    )
    return tools


_STDIO_PROCESS_WAIT_S = 2.0


async def _terminate_stdio_process_if_running(process: Process | None) -> None:
    """Last-resort stdio MCP subprocess cleanup when context unwind is partial."""
    if process is None or process.returncode is not None:
        return
    process.terminate()
    with contextlib.suppress(ProcessLookupError, TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=_STDIO_PROCESS_WAIT_S)


def _stdio_server_env(params: StdioServerParameters) -> dict[str, str]:
    if params.env is not None:
        return {**get_default_environment(), **params.env}
    return get_default_environment()


async def _stdio_stdout_reader(
    *,
    process: Process,
    read_stream_writer: Any,
    encoding: str,
    encoding_error_handler: str,
) -> None:
    if not process.stdout:
        raise RuntimeError("Opened MCP stdio process is missing stdout")
    try:
        async with read_stream_writer:
            buffer = ""
            async for chunk in TextReceiveStream(
                process.stdout,
                encoding=encoding,
                errors=encoding_error_handler,
            ):
                lines = (buffer + chunk).split("\n")
                buffer = lines.pop()
                for line in lines:
                    try:
                        message = jsonrpc_message_adapter.validate_json(line)
                    except Exception as exc:
                        logger.exception("Failed to parse JSONRPC message from MCP stdio server")
                        await read_stream_writer.send(exc)
                        continue
                    await read_stream_writer.send(SessionMessage(message))
    except anyio.ClosedResourceError:
        await anyio.lowlevel.checkpoint()


async def _stdio_stdin_writer(
    *,
    process: Process,
    write_stream_reader: Any,
    encoding: str,
    encoding_error_handler: str,
) -> None:
    if not process.stdin:
        raise RuntimeError("Opened MCP stdio process is missing stdin")
    try:
        async with write_stream_reader:
            async for session_message in write_stream_reader:
                payload = session_message.message.model_dump_json(by_alias=True, exclude_none=True)
                await process.stdin.send(
                    (payload + "\n").encode(encoding=encoding, errors=encoding_error_handler)
                )
    except anyio.ClosedResourceError:
        await anyio.lowlevel.checkpoint()


async def _shutdown_stdio_process(process: Process) -> None:
    if process.stdin:
        with contextlib.suppress(Exception):
            await process.stdin.aclose()
    try:
        with anyio.fail_after(PROCESS_TERMINATION_TIMEOUT):
            await process.wait()
    except TimeoutError:
        await _terminate_process_tree(process)
    except ProcessLookupError:
        pass


@asynccontextmanager
async def _tracked_stdio_client(params: StdioServerParameters):
    """Stdio MCP transport with an exposed process handle for forced teardown."""
    read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream(0)
    command = await _get_executable_command(params.command)
    process = cast(
        "Any",
        await _create_platform_compatible_process(
            command=command,
            args=params.args,
            env=_stdio_server_env(params),
            errlog=sys.stderr,
            cwd=params.cwd,
        ),
    )

    async def stdout_reader() -> None:
        await _stdio_stdout_reader(
            process=process,
            read_stream_writer=read_stream_writer,
            encoding=params.encoding,
            encoding_error_handler=params.encoding_error_handler,
        )

    async def stdin_writer() -> None:
        await _stdio_stdin_writer(
            process=process,
            write_stream_reader=write_stream_reader,
            encoding=params.encoding,
            encoding_error_handler=params.encoding_error_handler,
        )

    try:
        async with anyio.create_task_group() as tg, process:
            tg.start_soon(stdout_reader)
            tg.start_soon(stdin_writer)
            yield read_stream, write_stream, process
    finally:
        await _shutdown_stdio_process(process)
        await read_stream.aclose()
        await write_stream.aclose()
        await read_stream_writer.aclose()
        await write_stream_reader.aclose()


async def _connect_stdio_source(
    *,
    source_config: dict[str, Any],
    stack: AsyncExitStack,
) -> ClientSession | None:
    cmd = source_config.get("command")
    if not isinstance(cmd, str):
        raise ValueError("stdio MCP source requires a string 'command'")
    missing_env = _missing_stdio_env_vars(source_config)
    if missing_env:
        joined = ", ".join(missing_env)
        raise RuntimeError(
            f"Required worker environment variable(s) not set or empty: {joined}. "
            f"Set {joined} in .env and restart the worker container."
        )
    params = StdioServerParameters(
        command=cmd,
        args=source_config.get("args", []),
        cwd=source_config.get("cwd"),
        env=_resolve_stdio_subprocess_env(source_config),
    )
    transport = await stack.enter_async_context(_tracked_stdio_client(params))
    read_stream, write_stream, process = transport
    stack.push_async_callback(_terminate_stdio_process_if_running, process)
    session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
    await session.initialize()
    return session


async def _limit_goodbye(request: httpx2.Request) -> None:
    """Do not let a finished step wait for a server that ignores the end of the session."""
    if request.method == "DELETE":
        request.extensions["timeout"] = httpx2.Timeout(MCP_CALL_TIMEOUT_S).as_dict()


def _http_client(source_config: dict[str, Any]) -> httpx2.AsyncClient:
    """A client that waits for a tool as long as the step may run: the worker ends the step."""
    client = create_mcp_http_client(
        headers=_resolve_http_headers(source_config),
        timeout=httpx2.Timeout(_HTTP_CONNECT_TIMEOUT_S, read=None),
    )
    client.event_hooks = {"request": [_limit_goodbye]}
    return client


async def _shake_hands(session: ClientSession) -> None:
    try:
        await wait_for(session.initialize(), timeout=_HTTP_CONNECT_TIMEOUT_S)
    except TimeoutError as exc:
        raise TimeoutError(
            f"no answer to the MCP handshake within {_HTTP_CONNECT_TIMEOUT_S:g}s"
        ) from exc


async def connect_to_source(
    source_config: dict[str, Any], stack: AsyncExitStack
) -> ClientSession | None:
    """Connect to MCP server via Streamable HTTP or Stdio; register with stack for cleanup."""
    transport_type = source_config.get("transport", "streamable_http").lower()

    if transport_type == "streamable_http":
        url = source_config.get("url")
        if not url:
            logger.error("streamable_http source missing URL: %s", source_config)
            return None

        http_client = await stack.enter_async_context(_http_client(source_config))

        read_stream, write_stream = await stack.enter_async_context(
            streamable_http_client(url, http_client=http_client)
        )

        session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
        await _shake_hands(session)
        return session

    if transport_type == "stdio":
        return await _connect_stdio_source(source_config=source_config, stack=stack)

    return None
