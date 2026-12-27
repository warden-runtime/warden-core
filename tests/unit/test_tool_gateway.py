"""ToolGateway behaviour against a real in-memory MCP server."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from common.agent_adapter import ExecutionStepError
from common.plugins.context import ExecutionScope
from common.plugins.registry import get_registry
from common.skills import LOAD_SKILL_TOOL_NAME
from tests.fake_mcp import FakeMcpServer, FakeTool, install_servers
from workers.gateway import ToolArgumentsRejected, ToolGateway
from workers.gateway.routes import IDEMPOTENCY_META_KEY
from workers.resource_runtime import READ_RESOURCE_TOOL_NAME

KEY = "warden_idempotency_key"
REFUND_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "account": {"type": "string"},
        "amount": {"type": "integer", "minimum": 1, "description": "Cents to refund."},
        "reason": {"type": "string", "enum": ["fraud", "duplicate"]},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["account", "amount"],
}
KEYED_SCHEMA = {
    **REFUND_SCHEMA,
    "properties": {**REFUND_SCHEMA["properties"], KEY: {"type": "string"}},
    "required": [*REFUND_SCHEMA["required"], KEY],
}


def refund_server(schema: dict[str, Any] | None = None, **tool: Any) -> FakeMcpServer:
    return FakeMcpServer([FakeTool("refund", schema or REFUND_SCHEMA, **tool)])


def open_refund(monkeypatch, server: FakeMcpServer, **kwargs: Any):
    worker = install_servers(monkeypatch, bank=server)
    kwargs.setdefault("tool_specs", [{"name": "refund"}])
    return ToolGateway.open(worker_definition=worker, **kwargs)


def code_of(exc: pytest.ExceptionInfo[ExecutionStepError]) -> str | None:
    return exc.value.error_details.get("code")


# --- what the agent sees ---


@pytest.mark.asyncio
async def test_agent_sees_full_schema_without_controlled_arguments(monkeypatch):
    async with open_refund(
        monkeypatch, refund_server(KEYED_SCHEMA), bound_arguments={"account": "a-1"}
    ) as gateway:
        (tool,) = gateway.tools
    assert tool.description == "A fake tool."
    assert tool.input_schema["properties"] == {
        name: REFUND_SCHEMA["properties"][name] for name in ("amount", "reason", "tags")
    }
    assert tool.input_schema["required"] == ["amount"]


@pytest.mark.asyncio
async def test_only_allowlisted_tools_are_offered(monkeypatch):
    server = FakeMcpServer([FakeTool("refund"), FakeTool("drop_tables")])
    async with open_refund(monkeypatch, server) as gateway:
        assert [tool.name for tool in gateway.tools] == ["refund"]
        with pytest.raises(ExecutionStepError) as exc:
            await gateway.call("drop_tables", {})
    assert code_of(exc) == "TOOL_NOT_ALLOWED"
    assert server.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", ["github.get_issue", "github_get_issue"])
async def test_dotted_names_are_sanitized_for_the_agent_only(monkeypatch, allowed):
    server = FakeMcpServer([FakeTool("github.get_issue")])
    async with open_refund(monkeypatch, server, tool_specs=[{"name": allowed}]) as gateway:
        assert [tool.name for tool in gateway.tools] == ["github_get_issue"]
        assert gateway.tool_id("github_get_issue") == "github.get_issue"
        await gateway.call("github_get_issue", {})
    assert server.calls[0].tool == "github.get_issue"


# --- model-authored calls ---


@pytest.mark.asyncio
async def test_bound_arguments_override_the_model(monkeypatch):
    server = refund_server()
    async with open_refund(
        monkeypatch, server, bound_arguments={"account": "saga", "not_in_schema": 1}
    ) as gateway:
        result = await gateway.call("refund", {"account": "junk", "amount": "5", "reason": None})
    assert result.text == '{"ok": true}'
    assert server.calls[0].arguments == {"account": "saga", "amount": 5}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "mentions"),
    [
        ({"account": "a", "amount": 5, "amuont": 5}, "unknown argument(s): amuont"),
        ({"account": "a"}, "missing required argument(s): amount"),
        ({"account": "a", "amount": 0}, "amount"),
        ({"account": "a", "amount": 5, "reason": "whim"}, "reason"),
    ],
)
async def test_invalid_model_arguments_never_reach_the_tool(monkeypatch, arguments, mentions):
    server = refund_server()
    async with open_refund(monkeypatch, server) as gateway:
        with pytest.raises(ToolArgumentsRejected) as exc:
            await gateway.call("refund", arguments)
    assert mentions in str(exc.value)
    assert code_of(exc) == "TOOL_ARGUMENTS_INVALID"
    assert server.calls == []


@pytest.mark.asyncio
async def test_bad_bound_value_is_not_the_models_to_fix(monkeypatch):
    server = refund_server()
    async with open_refund(
        monkeypatch, server, bound_arguments={"account": {"secret": "s3"}}
    ) as gateway:
        with pytest.raises(ExecutionStepError) as exc:
            await gateway.call("refund", {"amount": 5})
    assert not isinstance(exc.value, ToolArgumentsRejected)
    assert code_of(exc) == "TOOL_BIND_INVALID"
    assert "s3" not in str(exc.value)
    assert server.calls == []


@pytest.mark.asyncio
async def test_model_cannot_choose_the_idempotency_key(monkeypatch):
    schema = {**KEYED_SCHEMA, "required": REFUND_SCHEMA["required"]}
    server = refund_server(schema)
    async with open_refund(monkeypatch, server) as gateway:
        await gateway.call("refund", {"account": "a", "amount": 5, KEY: "forged"})
    assert KEY not in server.calls[0].arguments


@pytest.mark.asyncio
async def test_open_schemas_accept_extra_arguments(monkeypatch):
    server = refund_server({**REFUND_SCHEMA, "additionalProperties": True})
    async with open_refund(monkeypatch, server) as gateway:
        await gateway.call("refund", {"account": "a", "amount": 5, "note": "hi"})
    assert server.calls[0].arguments["note"] == "hi"


@pytest.mark.asyncio
async def test_coercion_does_not_break_a_valid_call(monkeypatch):
    schema = {
        "type": "object",
        "properties": {"value": {"type": "string", "pattern": "^null$"}},
    }
    server = refund_server(schema)
    async with open_refund(monkeypatch, server) as gateway:
        await gateway.call("refund", {"value": "null"})
    assert server.calls[0].arguments == {"value": "null"}


# --- saga-authored calls ---


@pytest.mark.asyncio
async def test_exact_calls_are_not_repaired(monkeypatch):
    server = refund_server()
    async with open_refund(monkeypatch, server) as gateway:
        with pytest.raises(ToolArgumentsRejected):
            await gateway.call_exact("refund", {"account": "a", "amount": "5"}, idempotency_key="k")
        await gateway.call_exact(
            "refund", {"account": "a", "amount": 5, "reason": None}, idempotency_key="k"
        )
    assert [call.arguments for call in server.calls] == [{"account": "a", "amount": 5}]


@pytest.mark.asyncio
async def test_key_is_sent_as_metadata_when_the_tool_does_not_declare_it(monkeypatch):
    server = refund_server()
    async with open_refund(monkeypatch, server) as gateway:
        await gateway.call_exact("refund", {"account": "a", "amount": 5}, idempotency_key="k-1")
    assert server.calls[0].meta[IDEMPOTENCY_META_KEY] == "k-1"
    assert KEY not in server.calls[0].arguments


@pytest.mark.asyncio
@pytest.mark.parametrize(("authored", "expected"), [({}, "k-1"), ({KEY: "mine"}, "mine")])
async def test_key_is_also_an_argument_when_declared(monkeypatch, authored, expected):
    server = refund_server(KEYED_SCHEMA)
    async with open_refund(monkeypatch, server) as gateway:
        await gateway.call_exact(
            "refund", {"account": "a", "amount": 5, **authored}, idempotency_key="k-1"
        )
    assert server.calls[0].arguments[KEY] == expected
    assert server.calls[0].meta[IDEMPOTENCY_META_KEY] == expected


# --- results, schemas, hooks ---


@pytest.mark.asyncio
async def test_tool_errors_are_flagged_and_skip_output_validation(monkeypatch):
    server = refund_server(reply="no such account", is_error=True)
    specs = [{"name": "refund", "output_schema": {"type": "object", "required": ["id"]}}]
    async with open_refund(monkeypatch, server, tool_specs=specs) as gateway:
        result = await gateway.call("refund", {"account": "a", "amount": 5})
    assert result.is_error
    assert result.text == "Error: no such account"


@pytest.mark.asyncio
async def test_unenforceable_schema_fails_the_step(monkeypatch):
    server = refund_server({"type": "object", "properties": {"a": {"type": "nonsense"}}})
    with pytest.raises(ExecutionStepError) as exc:
        async with open_refund(monkeypatch, server):
            pass
    assert code_of(exc) == "TOOL_SCHEMA_INVALID"


@pytest.mark.asyncio
async def test_remote_schema_references_are_not_fetched(monkeypatch):
    server = refund_server(
        {"type": "object", "properties": {"a": {"$ref": "https://example.invalid/s.json"}}}
    )
    async with open_refund(monkeypatch, server) as gateway:
        with pytest.raises(ExecutionStepError) as exc:
            await gateway.call("refund", {"a": 1})
    assert code_of(exc) == "TOOL_SCHEMA_INVALID"
    assert server.calls == []


@pytest.mark.asyncio
async def test_hooks_see_requests_rejections_and_results(monkeypatch):
    hooks = get_registry().tools
    seen: list[str] = []
    for name in (
        "on_call_requested",
        "on_input_validation_passed",
        "on_input_validation_failed",
        "on_execution_completed",
    ):
        monkeypatch.setattr(
            hooks, name, AsyncMock(side_effect=lambda _n=name, **_: seen.append(_n)), raising=False
        )
    scope = ExecutionScope(
        namespace="default",
        trace_id="t",
        step_span_id="s",
        idempotency_key="i",
        command_type="DO_STEP",
        worker_name="w",
    )
    async with open_refund(
        monkeypatch, refund_server(), context={"execution_scope": scope}
    ) as gateway:
        with pytest.raises(ToolArgumentsRejected):
            await gateway.call("refund", {})
        await gateway.call("refund", {"account": "a", "amount": 5})
    assert seen == [
        "on_call_requested",
        "on_input_validation_failed",
        "on_call_requested",
        "on_input_validation_passed",
        "on_execution_completed",
    ]


# --- sources ---


@pytest.mark.asyncio
async def test_one_failing_source_does_not_hide_another(monkeypatch):
    worker = install_servers(monkeypatch, down=ConnectionError("refused"), bank=refund_server())
    async with ToolGateway.open(
        worker_definition=worker, tool_specs=[{"name": "refund"}]
    ) as gateway:
        assert [tool.name for tool in gateway.tools] == ["refund"]


@pytest.mark.asyncio
async def test_unserved_allowlist_entry_fails_the_step(monkeypatch):
    worker = install_servers(monkeypatch, down=ConnectionError("refused"))
    with pytest.raises(ExecutionStepError) as exc:
        async with ToolGateway.open(worker_definition=worker, tool_specs=[{"name": "refund"}]):
            pass
    assert code_of(exc) == "MCP_UNAVAILABLE"
    assert exc.value.error_details["missing_tools"] == ["refund"]
    assert "refused" in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["_submit", LOAD_SKILL_TOOL_NAME])
async def test_reserved_names_are_refused(monkeypatch, name):
    worker = install_servers(monkeypatch)
    with pytest.raises(ExecutionStepError) as exc:
        async with ToolGateway.open(worker_definition=worker, tool_specs=[{"name": name}]):
            pass
    assert code_of(exc) == "reserved_tool_name"


# --- resources and skills ---


@pytest.mark.asyncio
async def test_read_resource_checks_the_allowlist_before_the_network(monkeypatch):
    allowed, secret = "file:///cases/c-1.md", "file:///cases/c-2.md"
    server = FakeMcpServer(resources={allowed: "case one", secret: "case two"})
    worker = install_servers(monkeypatch, docs=server)
    async with ToolGateway.open(
        worker_definition=worker,
        tool_specs=[],
        resource_specs=[{"uri": "file:///cases/{case_id}.md"}],
        context={"saga_vars": {"case_id": "c-1"}},
    ) as gateway:
        result = await gateway.call(READ_RESOURCE_TOOL_NAME, {"uri": allowed})
        assert "case one" in result.text
        for uri in (secret, "file:///etc/passwd"):
            with pytest.raises(ExecutionStepError):
                await gateway.call(READ_RESOURCE_TOOL_NAME, {"uri": uri})
    assert server.reads == [allowed]


@pytest.mark.asyncio
async def test_resources_need_a_source(monkeypatch):
    worker = install_servers(monkeypatch)
    with pytest.raises(ExecutionStepError) as exc:
        async with ToolGateway.open(
            worker_definition=worker, tool_specs=[], resource_specs=[{"uri": "file:///a.md"}]
        ):
            pass
    assert code_of(exc) == "MCP_SOURCES_REQUIRED"


@pytest.mark.asyncio
async def test_skills_bring_their_tools_and_body(monkeypatch):
    skill = {
        "name": "triage",
        "description": "Classify.",
        "allowed_tools": ["refund"],
        "body": "Steps.",
    }
    async with open_refund(
        monkeypatch,
        refund_server(),
        tool_specs=[],
        skill_specs=[{"name": "triage"}],
        context={"skills_definition": [skill]},
    ) as gateway:
        assert [tool.name for tool in gateway.tools] == ["refund", LOAD_SKILL_TOOL_NAME]
        assert gateway.skills == [{"name": "triage", "description": "Classify."}]
        assert (await gateway.call(LOAD_SKILL_TOOL_NAME, {"name": "triage"})).text == "Steps."
        with pytest.raises(ExecutionStepError) as exc:
            await gateway.call(LOAD_SKILL_TOOL_NAME, {"name": "other"})
    assert code_of(exc) == "SKILL_NOT_ALLOWED"
