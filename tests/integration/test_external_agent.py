"""Reason steps on an external agent, end to end over real HTTP.

Worker command -> agent service -> tools through the worker's gateway -> engine event. The
agents use a stock MCP client and know nothing of Warden but the contract.
"""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
import uvicorn
from common.messaging.protocols import DeliveryLostError
from common.models import OutboxEvent, ProcessedCommand, SagaStepInstance, WorkerDefinition
from common.plugins.registry import get_registry
from common.topics import TOPIC_ORCHESTRATOR_EVENTS
from examples.external_agent.agent import app as example_agent
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from tests.fake_mcp import FakeMcpServer, FakeTool, install_servers
from tests.worker_hydration_helpers import seed_forward_step
from workers.adapters import external
from workers.gateway import ToolGateway, server, sources
from workers.gateway.server import agent_gateway
from workers.logic import handle_worker_command

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    Script = Callable[["Visit"], Awaitable[dict[str, Any] | Response]]

TRACE, SPAN = "a" * 32, "b" * 16
KEY = "external-agent-step"
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"approve": {"type": "boolean"}, "reason": {"type": "string"}},
    "required": ["approve"],
}
ORDER_SCHEMA = {
    "type": "object",
    "properties": {"order_id": {"type": "string"}, "tenant": {"type": "string"}},
    "required": ["order_id"],
    "additionalProperties": False,
}


class _TestServer(uvicorn.Server):
    def capture_signals(self) -> Any:
        from contextlib import nullcontext

        return nullcontext()


@asynccontextmanager
async def serve(app: Any) -> AsyncIterator[str]:
    listener = socket.create_server(("127.0.0.1", 0))
    server = _TestServer(
        uvicorn.Config(app, log_config=None, ws="none", lifespan="off", timeout_graceful_shutdown=1)
    )
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        await task


@dataclass
class Visit:
    """One request from Warden to the agent."""

    body: dict[str, Any]
    headers: dict[str, str]

    @asynccontextmanager
    async def tools(
        self, token: str | None = None, silence_limit: float = 30
    ) -> AsyncIterator[Client]:
        access = self.body["tools"]
        headers = {"Authorization": f"Bearer {token or access['token']}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=silence_limit) as http,
            Client(streamable_http_client(access["url"], http_client=http)) as client,
        ):
            yield client

    async def call(self, tool: str, **arguments: Any) -> Any:
        async with self.tools() as client:
            return await client.call_tool(tool, arguments)

    async def raw_status(self, token: str | None = None) -> int:
        access = self.body["tools"]
        async with httpx2.AsyncClient() as http:
            reply = await http.post(
                access["url"],
                headers={"Authorization": f"Bearer {token or access['token']}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
        return reply.status_code


@dataclass
class ScriptedAgent:
    """Answers each request with the next script; the last one repeats."""

    scripts: list[Script]
    visits: list[Visit] = field(default_factory=list)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        request = Request(scope, receive)
        visit = Visit(body=await request.json(), headers=dict(request.headers))
        self.visits.append(visit)
        script = self.scripts[min(len(self.visits), len(self.scripts)) - 1]
        reply = await script(visit)
        response = reply if isinstance(reply, Response) else JSONResponse(reply)
        await response(scope, receive, send)


def completed(**output: Any) -> dict[str, Any]:
    return {"status": "completed", "output": output}


async def approve(_visit: Visit) -> dict[str, Any]:
    return completed(approve=True)


@pytest.fixture
def orders() -> FakeMcpServer:
    return FakeMcpServer(
        tools=[
            FakeTool("get_order", ORDER_SCHEMA, reply='{"total": 40, "status": "paid"}'),
            FakeTool("delete_order"),
        ]
    )


@pytest.fixture(autouse=True)
async def gateway(monkeypatch, orders) -> AsyncIterator[None]:
    install_servers(monkeypatch, orders=orders)
    monkeypatch.setattr(external, "_RETRY_DELAYS_S", (0.01, 0.01))
    monkeypatch.setenv("AGENT_TOKEN", "agent-secret")
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]
    await agent_gateway.start(url=f"http://127.0.0.1:{port}", host="127.0.0.1", port=port)
    yield
    await agent_gateway.stop()


async def deploy(agent_url: str, *, timeout_seconds: int = 30, **step: Any) -> dict[str, Any]:
    """Store the worker and a step waiting for it; return the queued command."""
    await WorkerDefinition.create(
        namespace="default",
        name="refund-agent",
        version="1.0.0",
        body={
            "kind": "worker",
            "name": "refund-agent",
            "version": "1.0.0",
            "system_prompt": "You assess refunds.",
            "agent": {"url": f"{agent_url}/run", "auth_env": "AGENT_TOKEN"},
            "tool_sources": [{"name": "orders", "url": "http://orders.invalid/mcp"}],
        },
    )
    tools = [{"name": "get_order"}]
    await seed_forward_step(
        saga_trace_id=TRACE,
        step_span_id=SPAN,
        worker="refund-agent",
        prompt_definition="Assess order {{ order_id }}.",
        tools_allow=tools,
        tools_bind=step.get("tools_bind"),
        output_schema=OUTPUT_SCHEMA,
    )
    await SagaStepInstance.filter(span_id=SPAN).update(
        idempotency_key=KEY,
        timeout_seconds=timeout_seconds,
        facts_extractors=step.get("facts") or [],
    )
    return {
        "type": "DO_STEP",
        "namespace": "default",
        "saga_trace_id": TRACE,
        "step_span_id": SPAN,
        "worker_name": "refund-agent",
        "worker_version": "1.0.0",
        "idempotency_key": KEY,
        "prompt_ref": "p.j2",
        "arguments": {"order_id": "1234", **(step.get("arguments") or {})},
        "tool_specs": tools,
        "trace_context": {"traceparent": f"00-{TRACE}-{SPAN}-01"},
    }


async def reported() -> dict[str, Any]:
    [event] = await OutboxEvent.filter(destination_topic=TOPIC_ORCHESTRATOR_EVENTS)
    code = {"code": event.payload["error_code"]} if "error_code" in event.payload else {}
    return {"event": event.event_type, **code, **event.payload["output"]}


async def run(agent: Any, **options: Any) -> dict[str, Any]:
    async with serve(agent) as url:
        await handle_worker_command(await deploy(url, **options))
    return await reported()


async def test_example_agent_completes_a_step_and_warden_derives_the_facts(orders) -> None:
    facts = [{"tool": "get_order", "into": "order", "fields": {"status": "$.status"}}]
    result = await run(example_agent, facts=facts)
    assert result == {
        "event": "STEP_COMPLETED",
        "data": {"approve": True, "reason": "Order total is 40"},
        "facts": {"order": {"status": "paid"}},
    }
    assert [(call.tool, call.arguments) for call in orders.calls] == [
        ("get_order", {"order_id": "1234"})
    ]


async def test_request_carries_the_task_and_only_this_steps_tools() -> None:
    seen: list[Any] = []

    async def look(visit: Visit) -> dict[str, Any]:
        async with visit.tools() as client:
            seen.extend((await client.list_tools()).tools)
        return completed(approve=True)

    agent = ScriptedAgent([look])
    await run(agent, tools_bind=["tenant"], arguments={"tenant": "acme"})
    [visit] = agent.visits
    assert visit.headers["authorization"] == "Bearer agent-secret"
    assert TRACE in visit.headers["traceparent"]
    assert visit.body["contract"] == "2026-12"
    assert visit.body["step"] == {
        "id": "step-1",
        "namespace": "default",
        "saga_trace_id": TRACE,
        "step_span_id": SPAN,
    }
    assert 0 < visit.body["timeout_seconds"] <= 30
    assert visit.body["task"] == {
        "instructions": "You assess refunds.",
        "prompt": "Assess order 1234.",
        "input": {"order_id": "1234", "tenant": "acme"},
        "output_schema": OUTPUT_SCHEMA,
    }
    assert [tool.name for tool in seen] == ["get_order"]
    assert list(seen[0].input_schema["properties"]) == ["order_id"]


async def test_time_spent_connecting_to_tools_is_not_promised_to_the_agent(monkeypatch) -> None:
    connect = sources.connect_to_source

    async def slow(*args: Any) -> Any:
        await asyncio.sleep(0.5)
        return await connect(*args)

    monkeypatch.setattr(sources, "connect_to_source", slow)
    agent = ScriptedAgent([approve])
    await run(agent)
    assert agent.visits[0].body["timeout_seconds"] <= 29.5


async def test_bound_arguments_are_forced_on_the_agents_calls(orders) -> None:
    async def lookup(visit: Visit) -> dict[str, Any]:
        await visit.call("get_order", order_id="1234", tenant="someone-else")
        return completed(approve=True)

    await run(ScriptedAgent([lookup]), tools_bind=["tenant"], arguments={"tenant": "acme"})
    assert [call.arguments for call in orders.calls] == [{"order_id": "1234", "tenant": "acme"}]


async def test_agent_can_recover_from_rejected_arguments_and_refused_tools(
    orders, monkeypatch
) -> None:
    replies: list[Any] = []
    recorded: list[tuple[str, str]] = []

    async def record(*, tool_name: str, error_message: str, **_: Any) -> None:
        recorded.append((tool_name, error_message))

    monkeypatch.setattr(get_registry().tools, "on_input_validation_failed", record)

    async def stumble(visit: Visit) -> dict[str, Any]:
        replies.append(await visit.call("get_order"))
        replies.append(await visit.call("delete_order"))
        replies.append(await visit.call("get_order", order_id="1234"))
        return completed(approve=True)

    result = await run(ScriptedAgent([stumble]))
    assert result["event"] == "STEP_COMPLETED"
    texts = [reply.content[0].text for reply in replies]
    assert [reply.is_error for reply in replies] == [True, True, False]
    assert "TOOL_ARGUMENTS_INVALID" in texts[0]
    assert "TOOL_NOT_ALLOWED" in texts[1]
    assert [call.tool for call in orders.calls] == ["get_order"]
    assert [tool for tool, _ in recorded] == ["get_order", "delete_order"]


async def test_audit_hook_gets_what_warden_saw(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    async def after(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(get_registry().adapter, "after_reason_step", after)
    await run(example_agent)
    roles = [message.role for message in captured["messages"]]
    assert roles == ["system", "human", "assistant", "tool", "assistant"]
    assert captured["messages"][2].tool_calls[0].name == "get_order"
    assert json.loads(captured["messages"][-1].content)["approve"] is True


async def test_invalid_output_fails_the_step() -> None:
    async def wrong(_visit: Visit) -> dict[str, Any]:
        return completed(reason="forgot the decision")

    agent = ScriptedAgent([wrong])
    result = await run(agent)
    assert (result["event"], result["code"]) == ("STEP_FAILED", "OUTPUT_SCHEMA_VALIDATION_FAILED")
    assert len(agent.visits) == 1


async def test_agent_reported_failure_fails_the_step_without_retry() -> None:
    async def give_up(_visit: Visit) -> dict[str, Any]:
        return {"status": "failed", "error": {"code": "ORDER_NOT_FOUND", "message": "no 1234"}}

    agent = ScriptedAgent([give_up])
    result = await run(agent)
    assert (result["code"], result["agent_code"]) == ("AGENT_FAILED", "ORDER_NOT_FOUND")
    assert len(agent.visits) == 1


async def busy(_visit: Visit) -> Response:
    return Response("try later", status_code=503)


async def garbled(_visit: Visit) -> Response:
    return Response("<html>", media_type="text/html")


async def crash(_visit: Visit) -> Response:
    raise RuntimeError("agent bug")


@pytest.mark.parametrize("problem", [busy, garbled, crash])
async def test_attempt_without_tool_calls_is_retried_with_fresh_credentials(problem) -> None:
    agent = ScriptedAgent([problem, approve])
    assert (await run(agent))["event"] == "STEP_COMPLETED"
    first, second = (visit.body for visit in agent.visits)
    assert first["attempt_id"] != second["attempt_id"]
    assert first["tools"]["token"] != second["tools"]["token"]


async def test_retries_stop_after_three_attempts() -> None:
    agent = ScriptedAgent([busy])
    result = await run(agent)
    assert (result["code"], result["http_status"], result["attempts"]) == ("AGENT_ERROR", 503, 3)
    assert len(agent.visits) == 3


async def test_no_retry_once_a_tool_call_went_through() -> None:
    async def act_then_crash(visit: Visit) -> Response:
        await visit.call("get_order", order_id="1234")
        return Response(status_code=503)

    agent = ScriptedAgent([act_then_crash])
    assert (await run(agent))["code"] == "AGENT_ERROR"
    assert len(agent.visits) == 1


async def test_refused_calls_do_not_prevent_a_retry() -> None:
    async def refused_then_crash(visit: Visit) -> Response:
        await visit.call("delete_order")
        return Response(status_code=503)

    assert (await run(ScriptedAgent([refused_then_crash, approve])))["event"] == "STEP_COMPLETED"


@pytest.mark.parametrize("status", [302, 400, 401])
async def test_rejected_requests_are_not_retried(status: int) -> None:
    async def reject(_visit: Visit) -> Response:
        return Response(status_code=status, headers={"location": "/elsewhere"})

    agent = ScriptedAgent([reject])
    assert (await run(agent))["http_status"] == status
    assert len(agent.visits) == 1


async def test_unreachable_agent_fails_the_step() -> None:
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    await handle_worker_command(await deploy(f"http://127.0.0.1:{port}"))
    result = await reported()
    assert (result["code"], result["attempts"]) == ("AGENT_ERROR", 3)


async def test_token_is_checked_and_ends_with_the_attempt() -> None:
    during: list[int] = []

    async def probe(visit: Visit) -> dict[str, Any]:
        during.append(await visit.raw_status(token="wat_guess"))
        during.append(await visit.raw_status())
        return completed(approve=True)

    agent = ScriptedAgent([probe])
    await run(agent)
    assert during[0] == 401
    assert during[1] != 401
    assert await agent.visits[0].raw_status() == 401


async def test_timeout_ends_the_attempt_and_its_running_tool_call(monkeypatch) -> None:
    started, stopped = asyncio.Event(), asyncio.Event()

    async def slow_call(*_: Any, **__: Any) -> Any:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr("workers.gateway.routes.McpRoute._call_session", slow_call)

    async def hang(visit: Visit) -> dict[str, Any]:
        await visit.call("get_order", order_id="1234")
        return completed(approve=True)

    agent = ScriptedAgent([hang])
    result = await run(agent, timeout_seconds=1)
    assert (result["event"], result["code"]) == ("STEP_FAILED", "STEP_TIMEOUT")
    assert started.is_set()
    assert stopped.is_set()
    assert await agent.visits[0].raw_status() == 401


async def test_slow_tool_call_keeps_an_impatient_client_waiting(monkeypatch, orders) -> None:
    real_call = ToolGateway.call

    async def slow_call(self: ToolGateway, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(1)
        return await real_call(self, *args, **kwargs)

    monkeypatch.setattr(ToolGateway, "call", slow_call)
    monkeypatch.setattr(server, "_PROGRESS_INTERVAL_S", 0.1)
    beats: list[float] = []

    async def on_progress(progress: float, _total: float | None, _message: str | None) -> None:
        beats.append(progress)

    async def script(visit: Visit) -> dict[str, Any]:
        async with visit.tools(silence_limit=0.5) as client:
            result = await client.call_tool(
                "get_order", {"order_id": "1234"}, progress_callback=on_progress
            )
        return completed(approve="40" in result.content[0].text)

    result = await run(ScriptedAgent([script]))
    assert result["data"] == {"approve": True}
    assert len(orders.calls) == 1
    assert beats == sorted(beats) and len(beats) >= 3


async def test_worker_that_lost_the_step_forwards_no_more_calls(orders) -> None:
    called_once, claim_gone = asyncio.Event(), asyncio.Event()

    async def outlive_the_claim(visit: Visit) -> dict[str, Any]:
        await visit.call("get_order", order_id="1")
        called_once.set()
        await claim_gone.wait()
        await visit.call("get_order", order_id="2")
        return completed(approve=True)

    agent = ScriptedAgent([outlive_the_claim])
    async with serve(agent) as url:
        step = asyncio.create_task(handle_worker_command(await deploy(url)))
        await called_once.wait()
        await ProcessedCommand.filter(idempotency_key=KEY).delete()
        claim_gone.set()
        with pytest.raises(DeliveryLostError):
            await asyncio.wait_for(step, 10)
        assert await agent.visits[0].raw_status() == 401
    assert [call.arguments["order_id"] for call in orders.calls] == ["1"]
    assert not await OutboxEvent.filter(destination_topic=TOPIC_ORCHESTRATOR_EVENTS).exists()


async def test_another_worker_starts_over_after_a_crash() -> None:
    reached = asyncio.Event()

    async def hang(_visit: Visit) -> dict[str, Any]:
        reached.set()
        await asyncio.sleep(3)
        return completed(approve=False)

    agent = ScriptedAgent([hang, approve])
    async with serve(agent) as url:
        command = await deploy(url)
        crashed = asyncio.create_task(handle_worker_command(command))
        await reached.wait()
        crashed.cancel()
        await asyncio.gather(crashed, return_exceptions=True)
        assert await agent.visits[0].raw_status() == 401

        await ProcessedCommand.filter(idempotency_key=KEY).delete()  # what the reaper does
        await handle_worker_command(command)
    assert (await reported())["data"] == {"approve": True}
    assert agent.visits[0].body["attempt_id"] != agent.visits[1].body["attempt_id"]


async def test_misconfigured_worker_says_what_is_missing(monkeypatch) -> None:
    await agent_gateway.stop()
    agent = ScriptedAgent([approve])
    assert (await run(agent))["code"] == "GATEWAY_NOT_CONFIGURED"
    assert agent.visits == []


async def test_missing_agent_credential_fails_before_contacting_the_agent(monkeypatch) -> None:
    monkeypatch.delenv("AGENT_TOKEN")
    agent = ScriptedAgent([approve])
    assert (await run(agent))["code"] == "AGENT_AUTH_MISSING"
    assert agent.visits == []
