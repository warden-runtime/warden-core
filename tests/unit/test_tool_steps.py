"""Commit and compensation steps: one governed tool call, no agent."""

from __future__ import annotations

import json

import pytest
from common.agent_adapter import ExecutionStepError
from common.plugins.context import ExecutionScope
from tests.fake_mcp import FakeMcpServer, FakeTool, install_servers
from workers.gateway.routes import IDEMPOTENCY_META_KEY
from workers.tool_steps import run_commit_step, run_compensation_step

SCHEMA = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
SPECS = [{"name": "write_row"}]
SCOPE = ExecutionScope(
    namespace="default",
    trace_id="a" * 32,
    step_span_id="b" * 16,
    idempotency_key="rotated-per-command",
    command_type="DO_COMMIT",
    worker_name="w",
)


def _server(**tool) -> FakeMcpServer:
    return FakeMcpServer([FakeTool("write_row", SCHEMA, **tool)])


@pytest.mark.asyncio
async def test_commit_returns_tool_json_and_sends_the_stable_key(monkeypatch):
    server = _server(reply='{"inserted": 1}')
    result = await run_commit_step(
        worker_definition=install_servers(monkeypatch, db=server),
        arguments={"id": "x"},
        tool_specs=SPECS,
        context={"execution_scope": SCOPE},
    )
    assert result.output == {"data": {"inserted": 1}}
    (call,) = server.calls
    assert call.arguments == {"id": "x"}
    assert call.meta[IDEMPOTENCY_META_KEY] == f"fwd-{'a' * 32}-{'b' * 16}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments", "code", "calls"),
    [
        ({}, {"id": "x", "extra": 1}, "TOOL_ARGUMENTS_INVALID", 0),
        ({}, {}, "TOOL_ARGUMENTS_INVALID", 0),
        ({"reply": "[1]"}, {"id": "x"}, "commit_output_not_object", 1),
        ({"reply": "plain"}, {"id": "x"}, "commit_output_not_object", 1),
        ({"reply": "denied", "is_error": True}, {"id": "x"}, "TOOL_OUTPUT_ERROR", 1),
    ],
)
async def test_commit_failures(monkeypatch, tool, arguments, code, calls):
    server = _server(**tool)
    with pytest.raises(ExecutionStepError) as exc:
        await run_commit_step(
            worker_definition=install_servers(monkeypatch, db=server),
            arguments=arguments,
            tool_specs=SPECS,
            context={"execution_scope": SCOPE},
        )
    assert exc.value.error_details["code"] == code
    assert len(server.calls) == calls


@pytest.mark.asyncio
async def test_commit_enforces_step_output_schema(monkeypatch):
    with pytest.raises(ExecutionStepError) as exc:
        await run_commit_step(
            worker_definition=install_servers(monkeypatch, db=_server()),
            arguments={"id": "x"},
            tool_specs=SPECS,
            output_schema={"type": "object", "required": ["row_id"]},
        )
    assert exc.value.error_details["validation"] == "output_schema"


@pytest.mark.asyncio
async def test_compensation_records_the_full_result(monkeypatch):
    data = {"status": "voided", "detail": "x" * 9000}
    server = _server(reply=json.dumps(data))
    result = await run_compensation_step(
        worker_definition=install_servers(monkeypatch, db=server),
        arguments={"id": "x"},
        tool_specs=SPECS,
        idempotency_key="comp-1",
        context={"execution_scope": SCOPE},
    )
    assert result.output["rollback_status"] == "completed"
    assert result.output["data"] == data
    assert json.loads(result.output["tool_results"][0]["result"]) == data
    assert server.calls[0].meta[IDEMPOTENCY_META_KEY] == "comp-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("specs", [[], [{"name": "a"}, {"name": "b"}]])
async def test_exactly_one_tool_is_required(monkeypatch, specs):
    worker = install_servers(monkeypatch)
    with pytest.raises(ExecutionStepError) as commit:
        await run_commit_step(worker_definition=worker, arguments={}, tool_specs=specs)
    with pytest.raises(ExecutionStepError) as undo:
        await run_compensation_step(
            worker_definition=worker, arguments={}, tool_specs=specs, idempotency_key="k"
        )
    assert commit.value.error_details["code"] == "commit_tool_count"
    assert undo.value.error_details["code"] == "compensation_tool_count"
