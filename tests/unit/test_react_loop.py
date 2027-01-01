"""Unit tests for the native ReAct loop (workers.adapters.react_loop)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from common.agent_adapter import ExecutionStepError
from common.llm import ChatMessage, ChatResponse, ToolCall
from common.step_facts import extract_step_facts
from common.utils import tool_call_args_to_dict
from tests.fake_mcp import FakeMcpServer, FakeTool, gateway_for, install_servers
from workers.adapters.react_loop import (
    ReactLoopResult,
    _collect_last_tool_errors,
    run_react_loop,
)
from workers.gateway import ToolGateway


class _ScriptedLLM:
    """Minimal ChatModelPort test double."""

    def __init__(self, responses: list[ChatResponse]) -> None:
        self._responses = list(responses)

    def bind_tools(self, tools: object) -> _ScriptedLLM:
        return self

    async def ainvoke(self, messages: list[ChatMessage]) -> ChatResponse:
        if not self._responses:
            raise RuntimeError("no more scripted responses")
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_submit_mode_returns_payload_on_submit_call():
    llm = _ScriptedLLM(
        [
            ChatResponse(
                tool_calls=[
                    ToolCall(
                        name="_submit",
                        args={"result": {"summary": "Done.", "count": 2}},
                        id="1",
                    )
                ]
            )
        ]
    )
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(),
        max_turns=5,
    )
    assert result.submit_payload == {"summary": "Done.", "count": 2}
    assert len(result.transcript) == 2


@pytest.mark.asyncio
async def test_submit_mode_raises_when_no_submit(monkeypatch):
    """After one soft retry, a second text-only exit still fails closed."""
    monkeypatch.setenv("WARDEN_REACT_SUBMIT_TEXT_RETRIES", "1")
    llm = _ScriptedLLM(
        [
            ChatResponse(content='{"summary": "nope"}'),
            ChatResponse(content="still no tool call"),
        ]
    )
    with pytest.raises(ExecutionStepError) as exc_info:
        await run_react_loop(
            llm=llm,
            initial_messages=[ChatMessage(role="human", content="go")],
            gateway=gateway_for(),
            max_turns=5,
        )
    assert "no_submit_call" in str(exc_info.value.error_details or {})
    details = exc_info.value.error_details or {}
    assert details.get("code") == "no_submit_call"
    assert details.get("reason") == "model_text_exit"
    assert details.get("message")
    assert "still no tool call" in str(details.get("last_assistant_content") or "")


@pytest.mark.asyncio
async def test_submit_mode_text_exit_soft_retry_then_submit(monkeypatch):
    monkeypatch.setenv("WARDEN_REACT_SUBMIT_TEXT_RETRIES", "1")
    llm = _ScriptedLLM(
        [
            ChatResponse(content="**Bug**: I forgot to call the tool."),
            ChatResponse(
                tool_calls=[
                    ToolCall(
                        name="_submit",
                        args={"result": {"summary": "recovered", "feasible": True}},
                        id="1",
                    )
                ]
            ),
        ]
    )
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(),
        max_turns=5,
    )
    assert result.submit_payload == {"summary": "recovered", "feasible": True}
    # human nudge injected between prose assistant turn and successful _submit
    assert any(
        m.role == "human" and "_submit" in (m.content or "") and "plain text" in (m.content or "")
        for m in result.transcript
    )


@pytest.mark.asyncio
async def test_history_keeps_what_the_provider_needs_back():
    raw = [[{"type": "thinking", "signature": str(turn)}] for turn in range(3)]
    submit = ToolCall(name="_submit", args={"result": {"ok": True}}, id="3")
    llm = _ScriptedLLM(
        [
            ChatResponse(tool_calls=[ToolCall(name="nope", id="1")], provider_content=raw[0]),
            ChatResponse(content="prose, no tool call", provider_content=raw[1]),
            ChatResponse(tool_calls=[submit], provider_content=raw[2]),
        ]
    )
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(),
        max_turns=5,
    )
    answers = [m.provider_content for m in result.transcript if m.role == "assistant"]
    assert answers == raw


@pytest.mark.asyncio
async def test_submit_mode_text_exit_soft_retry_disabled(monkeypatch):
    monkeypatch.setenv("WARDEN_REACT_SUBMIT_TEXT_RETRIES", "0")
    llm = _ScriptedLLM([ChatResponse(content='{"summary": "nope"}')])
    with pytest.raises(ExecutionStepError) as exc_info:
        await run_react_loop(
            llm=llm,
            initial_messages=[ChatMessage(role="human", content="go")],
            gateway=gateway_for(),
            max_turns=5,
        )
    details = exc_info.value.error_details or {}
    assert details.get("reason") == "model_text_exit"
    assert '{"summary": "nope"}' in str(details.get("last_assistant_content") or "")


@pytest.mark.asyncio
async def test_submit_mode_text_exit_soft_retry_on_final_turn(monkeypatch):
    """Prose exit on the last scheduled turn still gets one bonus recovery call."""
    monkeypatch.setenv("WARDEN_REACT_SUBMIT_TEXT_RETRIES", "1")
    llm = _ScriptedLLM(
        [
            ChatResponse(tool_calls=[ToolCall(name="_submit", args={"result": {"n": 1}}, id="1")]),
        ]
    )
    # Warm path sanity: max_turns=1 with immediate submit still works
    ok = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(),
        max_turns=1,
    )
    assert ok.submit_payload == {"n": 1}

    llm2 = _ScriptedLLM(
        [
            ChatResponse(content="narrating instead of submitting"),
            ChatResponse(
                tool_calls=[
                    ToolCall(name="_submit", args={"result": {"n": 2}}, id="2"),
                ]
            ),
        ]
    )
    result = await run_react_loop(
        llm=llm2,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(),
        max_turns=1,
    )
    assert result.submit_payload == {"n": 2}


@pytest.mark.asyncio
async def test_submit_mode_mixed_batch_runs_tools_and_defers_submit():
    """`_submit` with other tools must not exit; non-submit tools still run."""
    mock_tool = MagicMock()
    mock_tool.name = "sandbox_write"
    mock_tool.ainvoke = AsyncMock(return_value="wrote /testbed/foo")

    llm = _ScriptedLLM(
        [
            ChatResponse(
                tool_calls=[
                    ToolCall(name="sandbox_write", args={"path": "/testbed/foo"}, id="1"),
                    ToolCall(
                        name="_submit",
                        args={"result": {"summary": "premature"}},
                        id="2",
                    ),
                ]
            ),
            ChatResponse(
                tool_calls=[
                    ToolCall(
                        name="_submit",
                        args={"result": {"summary": "after review"}},
                        id="3",
                    )
                ]
            ),
        ]
    )
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(mock_tool),
        max_turns=5,
    )
    assert result.submit_payload == {"summary": "after review"}
    mock_tool.ainvoke.assert_called_once()
    submit_rejects = [
        m
        for m in result.transcript
        if m.role == "tool"
        and m.name == "_submit"
        and "must be the only tool call" in (m.content or "")
    ]
    assert len(submit_rejects) == 1


@pytest.mark.asyncio
async def test_submit_mode_mixed_batch_submit_first_still_runs_other_tools():
    mock_tool = MagicMock()
    mock_tool.name = "sandbox_write"
    mock_tool.ainvoke = AsyncMock(return_value="wrote /testbed/bar")

    llm = _ScriptedLLM(
        [
            ChatResponse(
                tool_calls=[
                    ToolCall(
                        name="_submit",
                        args={"result": {"summary": "too early"}},
                        id="1",
                    ),
                    ToolCall(name="sandbox_write", args={}, id="2"),
                ]
            ),
            ChatResponse(
                tool_calls=[
                    ToolCall(
                        name="_submit",
                        args={"result": {"summary": "ok"}},
                        id="3",
                    )
                ]
            ),
        ]
    )
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(mock_tool),
        max_turns=5,
    )
    assert result.submit_payload == {"summary": "ok"}
    mock_tool.ainvoke.assert_called_once()


@pytest.mark.asyncio
async def test_submit_mode_model_text_exit_ignores_plain_text_tool_success(monkeypatch):
    monkeypatch.setenv("WARDEN_REACT_SUBMIT_TEXT_RETRIES", "1")
    mock_tool = MagicMock()
    mock_tool.name = "sandbox_write"
    mock_tool.ainvoke = AsyncMock(return_value="Successfully wrote file to /tmp/foo")

    llm = _ScriptedLLM(
        [
            ChatResponse(tool_calls=[ToolCall(name="sandbox_write", args={}, id="1")]),
            ChatResponse(content="I completed the sandbox work but forgot _submit."),
            ChatResponse(content="still forgot _submit after nudge"),
        ]
    )
    with pytest.raises(ExecutionStepError) as exc_info:
        await run_react_loop(
            llm=llm,
            initial_messages=[ChatMessage(role="human", content="go")],
            gateway=gateway_for(mock_tool),
            max_turns=5,
        )
    details = exc_info.value.error_details or {}
    assert details.get("reason") == "model_text_exit"
    assert not details.get("last_tool_errors")
    assert "still forgot _submit" in str(details.get("last_assistant_content") or "")


def test_collect_last_tool_errors_skips_plain_text_success():
    tool_results = [
        {"tool": "sandbox_write", "result": "Successfully wrote file to /tmp/foo"},
        {"tool": "lookup", "result": "MCP error: connection refused"},
    ]
    errors = _collect_last_tool_errors(tool_results)
    assert len(errors) == 1
    assert errors[0]["tool"] == "lookup"
    assert "MCP error: connection refused" in errors[0]["preview"]


async def _run_lookup(monkeypatch, reply: str, *, is_error: bool) -> ReactLoopResult:
    tool = FakeTool("lookup", reply=reply, is_error=is_error)
    async with ToolGateway.open(
        worker_definition=install_servers(monkeypatch, crm=FakeMcpServer([tool])),
        tool_specs=[{"name": "lookup"}],
    ) as gateway:
        return await run_react_loop(
            llm=_ScriptedLLM([_call("lookup"), _call("_submit", result={"ok": True})]),
            initial_messages=[ChatMessage(role="human", content="go")],
            gateway=gateway,
            max_turns=5,
        )


@pytest.mark.parametrize(
    "text",
    [
        "app.log:12 Input validation error: 'age' is required",
        "The API answers 'Invalid arguments for tool' when ...",
        "MCP error: connection refused",
    ],
)
async def test_successful_result_may_contain_any_words(monkeypatch, text):
    result = await _run_lookup(monkeypatch, text, is_error=False)
    assert result.submit_payload == {"ok": True}
    (entry,) = result.tool_results or []
    assert "is_error" not in entry
    assert entry["result"].startswith(text)


@pytest.mark.parametrize(
    "text", ["search backend: connection refused", "Input validation error: 'id' is required"]
)
async def test_every_error_a_tool_reports_goes_to_the_model(monkeypatch, text):
    result = await _run_lookup(monkeypatch, text, is_error=True)
    assert result.submit_payload == {"ok": True}
    (entry,) = result.tool_results or []
    assert entry["is_error"] is True
    assert entry["result"].startswith(f"Error: {text}")


async def test_plugin_can_make_a_reported_error_fail_the_step(monkeypatch, mocker):
    hook = mocker.patch(
        "workers.adapters.state_utils.tool_output_is_recoverable", return_value=False
    )
    await _run_lookup(monkeypatch, "fine", is_error=False)
    hook.assert_not_called()
    with pytest.raises(ExecutionStepError) as exc_info:
        await _run_lookup(monkeypatch, "sandbox is gone", is_error=True)
    assert exc_info.value.error_details["code"] == "TOOL_OUTPUT_ERROR"


@pytest.mark.asyncio
async def test_submit_mode_recoverable_edit_mismatch_feeds_back_then_submit():
    """search_replace-style mismatches must not abort the step; model gets another turn."""
    mock_tool = MagicMock()
    mock_tool.name = "search_replace_sandbox"
    mock_tool.ainvoke = AsyncMock(
        side_effect=[
            "Error: old_text not found in /testbed/lib/matplotlib/__init__.py",
            "ok",
        ]
    )

    llm = _ScriptedLLM(
        [
            ChatResponse(
                tool_calls=[
                    ToolCall(
                        name="search_replace_sandbox",
                        args={"path": "/x", "old_text": "a", "new_text": "b"},
                        id="1",
                    )
                ]
            ),
            ChatResponse(
                tool_calls=[
                    ToolCall(
                        name="search_replace_sandbox",
                        args={"path": "/x", "old_text": "aa", "new_text": "b"},
                        id="2",
                    )
                ]
            ),
            ChatResponse(
                tool_calls=[ToolCall(name="_submit", args={"result": {"ok": True}}, id="3")]
            ),
        ]
    )
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(mock_tool),
        max_turns=5,
    )
    assert result.submit_payload == {"ok": True}
    assert mock_tool.ainvoke.await_count == 2
    tool_msgs = [m for m in result.transcript if m.role == "tool"]
    assert any("old_text not found" in (m.content or "") for m in tool_msgs)
    assert any("read_file_sandbox" in (m.content or "") for m in tool_msgs)


@pytest.mark.asyncio
async def test_submit_mode_invoke_exception_directory_softens_then_submit():
    mock_tool = MagicMock()
    mock_tool.name = "read_file_sandbox"
    mock_tool.ainvoke = AsyncMock(
        side_effect=[
            IsADirectoryError("/testbed/docs"),
            "file contents",
        ]
    )

    llm = _ScriptedLLM(
        [
            ChatResponse(
                tool_calls=[
                    ToolCall(name="read_file_sandbox", args={"path": "/testbed/docs"}, id="1")
                ]
            ),
            ChatResponse(
                tool_calls=[
                    ToolCall(
                        name="read_file_sandbox", args={"path": "/testbed/docs/conf.py"}, id="2"
                    )
                ]
            ),
            ChatResponse(
                tool_calls=[ToolCall(name="_submit", args={"result": {"ok": True}}, id="3")]
            ),
        ]
    )
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(mock_tool),
        max_turns=5,
    )
    assert result.submit_payload == {"ok": True}
    assert mock_tool.ainvoke.await_count == 2
    tool_msgs = [m for m in result.transcript if m.role == "tool"]
    assert any("IsADirectoryError" in (m.content or "") for m in tool_msgs)
    assert any("list_dir_sandbox" in (m.content or "") for m in tool_msgs)


@pytest.mark.asyncio
async def test_submit_mode_invoke_infrastructure_exception_raises():
    mock_tool = MagicMock()
    mock_tool.name = "read_file_sandbox"
    mock_tool.ainvoke = AsyncMock(side_effect=ConnectionError("Connection refused"))

    llm = _ScriptedLLM(
        [ChatResponse(tool_calls=[ToolCall(name="read_file_sandbox", args={}, id="1")])]
    )
    with pytest.raises(ExecutionStepError) as exc_info:
        await run_react_loop(
            llm=llm,
            initial_messages=[ChatMessage(role="human", content="go")],
            gateway=gateway_for(mock_tool),
            max_turns=5,
        )
    assert (exc_info.value.error_details or {}).get("code") == "TOOL_INVOKE_FAILED"


@pytest.mark.asyncio
async def test_submit_mode_cancelled_error_propagates():
    import asyncio

    mock_tool = MagicMock()
    mock_tool.name = "echo"
    mock_tool.ainvoke = AsyncMock(side_effect=asyncio.CancelledError())

    llm = _ScriptedLLM([ChatResponse(tool_calls=[ToolCall(name="echo", args={}, id="1")])])
    with pytest.raises(asyncio.CancelledError):
        await run_react_loop(
            llm=llm,
            initial_messages=[ChatMessage(role="human", content="go")],
            gateway=gateway_for(mock_tool),
            max_turns=5,
        )


@pytest.mark.asyncio
async def test_submit_mode_empty_submit_payload():
    llm = _ScriptedLLM([ChatResponse(tool_calls=[ToolCall(name="_submit", args={}, id="1")])])
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(),
        max_turns=5,
    )
    assert result.submit_payload == {}


@pytest.mark.asyncio
async def test_mcp_tool_round_trip_then_submit():
    mock_tool = MagicMock()
    mock_tool.name = "lookup"
    mock_tool.ainvoke = AsyncMock(return_value='{"ok": true}')

    llm = _ScriptedLLM(
        [
            ChatResponse(tool_calls=[ToolCall(name="lookup", args={"id": "1"}, id="1")]),
            ChatResponse(
                tool_calls=[ToolCall(name="_submit", args={"result": {"summary": "done"}}, id="2")]
            ),
        ]
    )
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(mock_tool),
        max_turns=10,
    )
    assert result.submit_payload == {"summary": "done"}
    assert result.tool_results == [{"tool": "lookup", "result": '{"ok": true}'}]
    mock_tool.ainvoke.assert_called_once()


@pytest.mark.asyncio
async def test_tool_results_store_full_payload_without_truncation():
    large_payload = '{"totalCount": 1, "issues": [{"body": "' + ("z" * 8500) + '"}]}'
    mock_tool = MagicMock()
    mock_tool.name = "lookup"
    mock_tool.ainvoke = AsyncMock(return_value=large_payload)

    llm = _ScriptedLLM(
        [
            ChatResponse(tool_calls=[ToolCall(name="lookup", args={"id": "1"}, id="1")]),
            ChatResponse(
                tool_calls=[ToolCall(name="_submit", args={"result": {"summary": "done"}}, id="2")]
            ),
        ]
    )
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(mock_tool),
        max_turns=10,
    )
    assert result.tool_results is not None
    assert result.tool_results[0]["result"] == large_payload
    assert len(result.tool_results[0]["result"]) > 8000
    tool_messages = [m for m in result.transcript if m.role == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0].content == large_payload


@pytest.mark.asyncio
async def test_tool_call_args_to_dict_nested_and_scalar():
    """Shared normalizer preserves nested dicts; wraps non-dict primitives."""
    nested = {"payment_id": "pay-1", "meta": {"amount": 100}}
    assert tool_call_args_to_dict(nested) == nested
    assert tool_call_args_to_dict(42) == {"value": 42}
    assert tool_call_args_to_dict(None) == {}


@pytest.mark.asyncio
async def test_zero_max_turns_raises_no_submit():
    """Exhausting the turn budget with no tool rounds uses no_submit_call."""
    initial_messages = [ChatMessage(role="human", content="go")]
    llm = _ScriptedLLM([])
    with pytest.raises(ExecutionStepError) as exc_info:
        await run_react_loop(
            llm=llm,
            initial_messages=initial_messages,
            gateway=gateway_for(),
            max_turns=0,
        )
    details = exc_info.value.error_details or {}
    assert details.get("code") == "no_submit_call"
    assert details.get("reason") == "max_turns_exceeded"


@pytest.mark.asyncio
async def test_submit_mode_raises_when_step_token_budget_exceeded():
    from common.execution_usage import WorkerUsageAccumulator
    from common.llm import TokenUsage

    usage_acc = WorkerUsageAccumulator()
    llm = _ScriptedLLM(
        [
            ChatResponse(
                tool_calls=[ToolCall(name="sandbox_write", args={}, id="1")],
                usage=TokenUsage(prompt_tokens=40, completion_tokens=10, total_tokens=50),
            ),
            ChatResponse(
                tool_calls=[
                    ToolCall(
                        name="_submit",
                        args={"result": {"summary": "done"}},
                        id="2",
                    )
                ],
                usage=TokenUsage(prompt_tokens=40, completion_tokens=10, total_tokens=50),
            ),
        ]
    )
    mock_tool = MagicMock()
    mock_tool.name = "sandbox_write"
    mock_tool.ainvoke = AsyncMock(return_value="ok")

    with pytest.raises(ExecutionStepError) as exc_info:
        await run_react_loop(
            llm=llm,
            initial_messages=[ChatMessage(role="human", content="go")],
            gateway=gateway_for(mock_tool),
            max_turns=5,
            usage_acc=usage_acc,
            max_step_tokens=60,
        )
    details = exc_info.value.error_details or {}
    assert details.get("code") == "STEP_TOKEN_LIMIT_EXCEEDED"
    assert details.get("tokens_used") == 100
    assert details.get("max_step_tokens") == 60
    assert details.get("prompt_tokens") == 80
    assert details.get("completion_tokens") == 20
    assert usage_acc.total_tokens == 100


@pytest.mark.asyncio
async def test_unlimited_token_budget_when_max_step_tokens_none():
    """max_step_tokens=None must not abort on large provider totals."""
    from common.execution_usage import WorkerUsageAccumulator
    from common.llm import TokenUsage

    usage_acc = WorkerUsageAccumulator()
    llm = _ScriptedLLM(
        [
            ChatResponse(
                tool_calls=[
                    ToolCall(
                        name="_submit",
                        args={"result": {"summary": "done"}},
                        id="1",
                    )
                ],
                usage=TokenUsage(prompt_tokens=500, completion_tokens=50, total_tokens=550),
            )
        ]
    )
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(),
        max_turns=5,
        usage_acc=usage_acc,
        max_step_tokens=None,
    )
    assert result.submit_payload == {"summary": "done"}
    assert usage_acc.total_tokens == 550


def _call(name: str, **args: object) -> ChatResponse:
    return ChatResponse(tool_calls=[ToolCall(name=name, args=args, id=name)])


@pytest.mark.asyncio
async def test_rejected_arguments_are_recoverable_and_do_not_hide_facts(monkeypatch):
    """The model reads the rejection and continues; facts still come from the call that ran."""
    schema = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
    server = FakeMcpServer([FakeTool("crm.lookup", schema, reply='{"name": "Ada"}')])
    async with ToolGateway.open(
        worker_definition=install_servers(monkeypatch, crm=server),
        tool_specs=[{"name": "crm.lookup"}],
    ) as gateway:
        result = await run_react_loop(
            llm=_ScriptedLLM(
                [
                    _call("crm_lookup", id="1"),
                    _call("crm_lookup", idd="1"),
                    _call("_submit", result={"summary": "done"}),
                ]
            ),
            initial_messages=[ChatMessage(role="human", content="go")],
            gateway=gateway,
            max_turns=5,
        )
    assert result.submit_payload == {"summary": "done"}
    assert len(server.calls) == 1
    ran, rejected = result.tool_results or []
    assert ran == {"tool": "crm.lookup", "result": '{"name": "Ada"}'}
    assert rejected["rejected"] is True
    assert "unknown argument(s): idd" in rejected["result"]
    facts = extract_step_facts(
        result.tool_results,
        [{"tool": "crm.lookup", "into": "customer", "fields": {"name": "$.name"}}],
    )
    assert "Ada" in str(facts)


@pytest.mark.asyncio
async def test_disallowed_tool_is_refused_and_the_model_told_so():
    allowed = MagicMock(ainvoke=AsyncMock(return_value="ok"))
    allowed.name = "write"
    batch = ChatResponse(
        tool_calls=[
            ToolCall(name="drop_tables", args={}, id="1"),
            ToolCall(name="write", args={}, id="2"),
        ]
    )
    result = await run_react_loop(
        llm=_ScriptedLLM([batch, _call("_submit", result={"summary": "done"})]),
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(allowed),
        max_turns=5,
    )
    refused, ran = result.tool_results or []
    assert refused["rejected"] is True
    assert "'drop_tables' not in allowlist. Allowed: write." in refused["result"]
    assert ran == {"tool": "write", "result": "ok"}
    assert result.submit_payload == {"summary": "done"}


@pytest.mark.parametrize(
    ("tool", "arguments", "reason"),
    [
        ("read_resource", {"uri": "file:///etc/passwd"}, "not in the step allowlist"),
        ("read_resource", {"uri": "file:///cases/c-2.md"}, "mismatch"),
        ("read_resource", {"uri": "file:///cases/..%2fc-1.md"}, "traversal"),
        ("load_skill", {"name": "other"}, "skills.allow"),
    ],
)
@pytest.mark.asyncio
async def test_refused_resource_or_skill_is_told_to_the_model(monkeypatch, tool, arguments, reason):
    server = FakeMcpServer(resources={"file:///cases/c-1.md": "case one"})
    call = ChatResponse(tool_calls=[ToolCall(name=tool, args=arguments, id="1")])
    async with ToolGateway.open(
        worker_definition=install_servers(monkeypatch, docs=server),
        tool_specs=[],
        resource_specs=[{"uri": "file:///cases/{case_id}.md"}],
        skill_specs=[{"name": "triage"}],
        context={
            "saga_vars": {"case_id": "c-1"},
            "skills_definition": [{"name": "triage", "body": "Steps."}],
        },
    ) as gateway:
        result = await run_react_loop(
            llm=_ScriptedLLM([call, _call("_submit", result={"ok": "yes"})]),
            initial_messages=[ChatMessage(role="human", content="go")],
            gateway=gateway,
            max_turns=5,
        )
    (refused,) = result.tool_results or []
    assert refused["rejected"] is True
    assert reason in refused["result"]
    assert result.submit_payload == {"ok": "yes"}
    assert server.reads == []


@pytest.mark.parametrize(
    ("finish", "code"), [("truncated", "MODEL_OUTPUT_TRUNCATED"), ("refused", "MODEL_REFUSED")]
)
async def test_unfinished_turn_does_not_act_on_its_tool_calls(finish, code):
    submit = ToolCall(name="_submit", args={"result": {"ok": True}}, id="1")
    llm = _ScriptedLLM([ChatResponse(tool_calls=[submit], finish=finish)])
    with pytest.raises(ExecutionStepError) as exc_info:
        await run_react_loop(
            llm=llm,
            initial_messages=[ChatMessage(role="human", content="go")],
            gateway=gateway_for(),
            max_turns=5,
        )
    assert (exc_info.value.error_details or {})["code"] == code


async def test_unreadable_submit_arguments_go_back_to_the_model():
    broken = ToolCall(name="_submit", id="1", args_error="arguments are not valid JSON")
    fixed = ToolCall(name="_submit", args={"result": {"ok": True}}, id="2")
    llm = _ScriptedLLM([ChatResponse(tool_calls=[broken]), ChatResponse(tool_calls=[fixed])])
    result = await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(),
        max_turns=5,
    )
    assert result.submit_payload == {"ok": True}
    feedback = next(msg for msg in result.transcript if msg.role == "tool")
    assert "not valid JSON" in feedback.content
    assert feedback.tool_call_id == "1"


async def test_transcript_only_grows_across_turns():
    """Prompt caching needs each request to start with the whole previous one."""

    class _RecordingLLM(_ScriptedLLM):
        requests: list[list[ChatMessage]] = []

        async def ainvoke(self, messages: list[ChatMessage]) -> ChatResponse:
            self.requests.append(list(messages))
            return await super().ainvoke(messages)

    turns = 12
    unreadable = [
        ChatResponse(tool_calls=[ToolCall(name="_submit", id=str(n), args_error="bad JSON")])
        for n in range(turns - 1)
    ]
    submit = ToolCall(name="_submit", args={"result": {"ok": True}}, id="done")
    llm = _RecordingLLM([*unreadable, ChatResponse(tool_calls=[submit])])
    await run_react_loop(
        llm=llm,
        initial_messages=[ChatMessage(role="human", content="go")],
        gateway=gateway_for(),
        max_turns=turns,
    )
    assert len(llm.requests) == turns
    for before, after in zip(llm.requests, llm.requests[1:], strict=False):
        assert after[: len(before)] == before
