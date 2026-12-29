"""Anthropic adapter against a fake (streamed) Messages API."""

import pytest
from common.llm import ChatMessage, ToolCall, ToolDefinition
from tests.fake_llm_http import (
    FakeEndpoint,
    claude_cut_off_stream,
    claude_message,
    claude_stream_error,
    error_reply,
)
from workers.llm.anthropic import DEFAULT_MAX_TOKENS, AnthropicChatAdapter
from workers.llm.retry_policy import is_transient_llm_error

CACHE = {"type": "ephemeral", "ttl": "5m"}
HI = [ChatMessage(role="human", content="Hi")]
SCHEMA = {
    "type": "object",
    "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
    "required": ["a"],
}


def _adapter(endpoint: FakeEndpoint, **kwargs) -> AnthropicChatAdapter:
    return AnthropicChatAdapter("claude-test", "k", client=endpoint.anthropic(), **kwargs)


async def test_transcript_is_sent_in_anthropic_form():
    endpoint = FakeEndpoint(claude_message("ok"))
    await _adapter(endpoint).ainvoke(
        [
            ChatMessage(role="system", content="sys"),
            ChatMessage(role="human", content="hi"),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(name="f", args={"q": 1}, id="a1"),
                    ToolCall(name="f", args={"q": 2}, id="a2"),
                ],
            ),
            ChatMessage(role="tool", content="r1", tool_call_id="a1"),
            ChatMessage(role="tool", content="r2", tool_call_id="a2"),
            ChatMessage(role="human", content="go on"),
        ]
    )
    body = endpoint.body
    assert body["system"] == [{"type": "text", "text": "sys", "cache_control": CACHE}]
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "a1", "name": "f", "input": {"q": 1}},
                {"type": "tool_use", "id": "a2", "name": "f", "input": {"q": 2}},
            ],
        },
        # Both results and the follow-up belong to one user turn.
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "a1", "content": "r1"},
                {"type": "tool_result", "tool_use_id": "a2", "content": "r2"},
                {"type": "text", "text": "go on"},
            ],
        },
    ]


async def test_answer_with_thinking_is_sent_back_unchanged():
    endpoint = FakeEndpoint(
        claude_message(" ", tool_calls=[("f", '{"q": 1}', "t1")], thinking="sig"),
        claude_message("ok"),
    )
    adapter = _adapter(endpoint)
    answer = await adapter.ainvoke(HI)
    said = ChatMessage(
        role="assistant",
        content=answer.content or "",
        tool_calls=answer.tool_calls,
        provider_content=answer.provider_content,
    )
    await adapter.ainvoke([*HI, said, ChatMessage(role="tool", content="r", tool_call_id="t1")])
    assert endpoint.bodies[1]["messages"][1] == {
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": " "},
            {"type": "tool_use", "id": "t1", "name": "f", "input": {"q": 1}},
        ],
    }
    assert "sig" not in said.model_dump_json()  # audit hooks do not get it


async def test_blank_assistant_turn_is_left_out():
    endpoint = FakeEndpoint(claude_message("ok"))
    blank = ChatMessage(role="assistant", content="  ")
    await _adapter(endpoint).ainvoke([*HI, blank, ChatMessage(role="human", content="again")])
    (turn,) = endpoint.body["messages"]
    assert [block["text"] for block in turn["content"]] == ["Hi", "again"]


async def test_caching_covers_tools_and_growing_prefix():
    endpoint = FakeEndpoint(claude_message("ok"))
    tools = [ToolDefinition(name="first"), ToolDefinition(name="last")]
    await _adapter(endpoint).bind_tools(tools).ainvoke(HI)
    first, last = endpoint.body["tools"]
    assert "cache_control" not in first
    assert last["cache_control"] == CACHE
    assert endpoint.body["cache_control"] == CACHE


async def test_max_tokens_always_sent_and_temperature_never():
    endpoint = FakeEndpoint(claude_message("a"), claude_message("b"))
    await _adapter(endpoint).ainvoke(HI)
    await _adapter(endpoint, max_tokens=99).bind_tools([]).ainvoke(HI)
    assert [body["max_tokens"] for body in endpoint.bodies] == [DEFAULT_MAX_TOKENS, 99]
    assert all("temperature" not in body for body in endpoint.bodies)


async def test_text_tool_calls_and_usage_are_returned():
    endpoint = FakeEndpoint(
        claude_message(
            "Part one.", "Part two.", tool_calls=[("f", '{"q": 1}', "t1")], stop_reason="tool_use"
        )
    )
    response = await _adapter(endpoint).ainvoke(HI)
    assert response.content == "Part one.\nPart two."
    assert response.tool_calls == [ToolCall(name="f", args={"q": 1}, id="t1")]
    assert response.finish == "complete"
    assert response.usage is not None
    # Cached input counts as prompt tokens: 10 fresh + 3 read + 2 written.
    assert response.usage.model_dump() == {
        "prompt_tokens": 15,
        "completion_tokens": 5,
        "total_tokens": 20,
        "model_id": "claude-test",
        "details": {"cache_read_tokens": 3, "cache_write_tokens": 2, "reasoning_tokens": 4},
    }


@pytest.mark.parametrize(
    ("stop_reason", "finish"),
    [
        ("max_tokens", "truncated"),
        ("model_context_window_exceeded", "truncated"),
        ("refusal", "refused"),
    ],
)
async def test_unfinished_answers_are_marked(stop_reason, finish):
    endpoint = FakeEndpoint(claude_message("cut", stop_reason=stop_reason))
    assert (await _adapter(endpoint).ainvoke(HI)).finish == finish


async def test_ainvoke_json_sends_a_closed_schema_uncached():
    endpoint = FakeEndpoint(claude_message('{"a": "x"}'))
    messages = [ChatMessage(role="system", content="sys"), *HI]
    response = await _adapter(endpoint).ainvoke_json(messages, SCHEMA)
    assert response is not None
    assert response.content == '{"a": "x"}'
    assert endpoint.body["output_config"] == {
        "format": {"type": "json_schema", "schema": {**SCHEMA, "additionalProperties": False}}
    }
    assert "cache_control" not in str(endpoint.body)


async def test_schema_enforcement_failure_discards_the_answer_but_counts_it():
    endpoint = FakeEndpoint(claude_message('{"a":', stop_reason="schema_enforcement_failed"))
    response = await _adapter(endpoint).ainvoke_json(HI, SCHEMA)
    assert response is not None
    assert response.content is None
    assert response.usage is not None
    assert response.usage.total_tokens == 20


@pytest.mark.parametrize(
    ("reply", "transient"),
    [
        (error_reply(529), True),
        (error_reply(400), False),
        (claude_stream_error("overloaded_error"), True),
        (claude_stream_error("invalid_request_error"), False),
        (claude_cut_off_stream(), True),
    ],
)
async def test_failures_are_raised_and_classified(reply, transient):
    with pytest.raises(Exception) as exc_info:
        await _adapter(FakeEndpoint(reply)).ainvoke(HI)
    assert is_transient_llm_error(exc_info.value) is transient
