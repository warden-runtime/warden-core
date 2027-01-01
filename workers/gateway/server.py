"""Serve a step's tools over MCP to an agent that runs as its own service.

Each attempt at a step has its own address and token. Both stop working when the attempt
ends, so an agent that is still running afterwards can no longer act through Warden.
"""

from __future__ import annotations

import asyncio
import contextvars
import hmac
import logging
import secrets
import socket
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Any

import uvicorn
from common.agent_adapter import ExecutionStepError
from common.execution_timing import elapsed_ms
from common.llm import ChatMessage, ToolCall
from common.tool_failure import (
    format_tool_invoke_exception,
    tool_invoke_exception_is_infrastructure,
)
from mcp import types as mcp_types
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.responses import JSONResponse

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from common.execution_timing import WorkerTimingAccumulator
    from mcp.server.context import ServerRequestContext
    from starlette.types import Receive, Scope, Send
    from workers.gateway.gateway import ToolGateway

logger = logging.getLogger(__name__)

_SHUTDOWN_GRACE_S = 5
# Clients take silence for a dead server: Claude's Agent SDK drops a call after 60 seconds,
# asks the model to go on, and the model calls again while the first call still runs.
_PROGRESS_INTERVAL_S = 20.0


def _error_text(code: str, message: str) -> str:
    return f"Error: {code}: {message}"


class AgentAttempt:
    """One attempt by an external agent: its credentials, and what it did with tools."""

    def __init__(
        self,
        gateway: ToolGateway,
        *,
        base_url: str,
        timing: WorkerTimingAccumulator | None = None,
    ) -> None:
        self.id = str(uuid.uuid4())
        self.token = f"wat_{secrets.token_urlsafe(32)}"
        self.url = f"{base_url.rstrip('/')}/v1/attempts/{self.id}/mcp"
        # True once a call may have reached a tool, whatever came of it.
        self.tool_call_forwarded = False
        self.tool_results: list[dict[str, Any]] = []
        self.transcript: list[ChatMessage] = []
        self._gateway = gateway
        self._timing = timing
        self._calls: set[asyncio.Task[mcp_types.CallToolResult]] = set()
        # Requests arrive on the server's tasks; run calls in the step's trace and context.
        self._context = contextvars.copy_context()
        self._sessions = StreamableHTTPSessionManager(
            Server("warden", on_list_tools=self._list_tools, on_call_tool=self._call_tool),
            # Answers are streamed, so that progress can be sent before the result.
            json_response=False,
            stateless=True,
        )

    def accepts(self, authorization: str) -> bool:
        return hmac.compare_digest(authorization.encode(), f"Bearer {self.token}".encode())

    @asynccontextmanager
    async def serving(self) -> AsyncIterator[None]:
        async with self._sessions.run():
            try:
                yield
            finally:
                await self._stop_calls()

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._sessions.handle_request(scope, receive, send)

    async def _stop_calls(self) -> None:
        calls = list(self._calls)
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)

    async def _list_tools(self, _ctx: Any, _params: Any) -> mcp_types.ListToolsResult:
        return mcp_types.ListToolsResult(
            tools=[
                mcp_types.Tool(
                    name=tool.name, description=tool.description, input_schema=tool.input_schema
                )
                for tool in self._gateway.tools
            ]
        )

    async def _call_tool(
        self, ctx: ServerRequestContext, params: mcp_types.CallToolRequestParams
    ) -> mcp_types.CallToolResult:
        # A task of its own: it ends with the attempt, not with the agent's connection.
        call = asyncio.create_task(
            self._run_call(params.name, params.arguments or {}), context=self._context.copy()
        )
        self._calls.add(call)
        call.add_done_callback(self._calls.discard)
        beats = 0
        while not (await asyncio.wait({call}, timeout=_PROGRESS_INTERVAL_S))[0]:
            beats += 1
            await ctx.session.report_progress(beats)
        if call.cancelled():
            return _tool_reply(_error_text("ATTEMPT_OVER", "this attempt has ended"), True)
        return call.result()

    async def _run_call(self, name: str, arguments: dict[str, Any]) -> mcp_types.CallToolResult:
        refused = False
        started = time.perf_counter()
        try:
            result = await self._gateway.call(name, arguments)
            text, is_error = result.text, result.is_error
        except ExecutionStepError as exc:
            refused = True
            text, is_error = _error_text(str(exc.error_details.get("code")), str(exc)), True
        except Exception as exc:
            logger.exception("Tool %s failed for attempt %s", name, self.id)
            text, is_error = _failed_call_text(exc), True
        finally:
            if not refused and not self._gateway.is_virtual(name):
                self.tool_call_forwarded = True
            if self._timing is not None:
                self._timing.add_ms("tool_ms", elapsed_ms(started))
        self._record(name, arguments, text, is_error=is_error, refused=refused)
        return _tool_reply(text, is_error)

    def _record(
        self, name: str, arguments: dict[str, Any], text: str, *, is_error: bool, refused: bool
    ) -> None:
        entry: dict[str, Any] = {"tool": self._gateway.tool_id(name), "result": text}
        if is_error:
            entry["is_error"] = True
        if refused:
            entry["rejected"] = True
        self.tool_results.append(entry)
        call = ToolCall(name=name, args=arguments, id=str(uuid.uuid4()))
        self.transcript += [
            ChatMessage(role="assistant", content="", tool_calls=[call]),
            ChatMessage(role="tool", content=text, tool_call_id=call.id, name=name),
        ]


def _failed_call_text(exc: Exception) -> str:
    detail = format_tool_invoke_exception(exc)
    if not tool_invoke_exception_is_infrastructure(exc):
        return detail
    return _error_text("TOOL_INVOKE_FAILED", detail.removeprefix("Error: "))


def _tool_reply(text: str, is_error: bool) -> mcp_types.CallToolResult:
    return mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type="text", text=text)], is_error=is_error
    )


class _HttpServer(uvicorn.Server):
    """Leaves process signals to the worker."""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class AgentGateway:
    """The worker's HTTP endpoint for external agents. Knows only attempts in progress."""

    def __init__(self) -> None:
        self._base_url: str | None = None
        self._attempts: dict[str, AgentAttempt] = {}
        self._server: _HttpServer | None = None
        self._serving: asyncio.Task[None] | None = None

    async def start(self, *, url: str, host: str, port: int) -> None:
        """Listen on ``host:port``; agents are told to connect to ``url``."""
        listener = socket.create_server((host, port))
        self._server = _HttpServer(
            uvicorn.Config(
                self,
                log_config=None,
                access_log=False,
                ws="none",
                lifespan="off",
                timeout_graceful_shutdown=_SHUTDOWN_GRACE_S,
            )
        )
        self._serving = asyncio.create_task(self._server.serve(sockets=[listener]))
        self._base_url = url
        logger.info("Agent gateway listening on %s:%d, reachable at %s", host, port, url)

    async def stop(self) -> None:
        if self._server is None or self._serving is None:
            return
        self._server.should_exit = True
        await asyncio.gather(self._serving, return_exceptions=True)
        self._server = self._serving = self._base_url = None

    @asynccontextmanager
    async def attempt(
        self, gateway: ToolGateway, *, timing: WorkerTimingAccumulator | None = None
    ) -> AsyncIterator[AgentAttempt]:
        """Give an agent access to ``gateway`` for the duration of the block."""
        if self._base_url is None:
            message = "External agents need WARDEN_GATEWAY_URL to be set on the worker"
            raise ExecutionStepError(
                message, error_details={"code": "GATEWAY_NOT_CONFIGURED", "message": message}
            )
        attempt = AgentAttempt(gateway, base_url=self._base_url, timing=timing)
        async with attempt.serving():
            self._attempts[attempt.id] = attempt
            try:
                yield attempt
            finally:
                del self._attempts[attempt.id]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        attempt = self._authorized_attempt(scope)
        if attempt is None:
            response = JSONResponse(
                {"error": "unknown attempt, wrong token, or the attempt is over"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await attempt.handle(scope, receive, send)

    def _authorized_attempt(self, scope: Scope) -> AgentAttempt | None:
        # The public URL may add a path prefix, so match from the end.
        parts = scope["path"].rstrip("/").split("/")
        if len(parts) < 4 or parts[-4:-2] != ["v1", "attempts"] or parts[-1] != "mcp":
            return None
        attempt = self._attempts.get(parts[-2])
        header = next((v for k, v in scope["headers"] if k == b"authorization"), b"")
        if attempt is None or not attempt.accepts(header.decode("latin-1")):
            return None
        return attempt


agent_gateway = AgentGateway()
