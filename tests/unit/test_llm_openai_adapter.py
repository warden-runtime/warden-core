"""OpenAI adapter against a fake Chat Completions endpoint."""

import httpx2
import openai
import pytest
from common.llm import ChatMessage, ToolCall, ToolDefinition
from tests.fake_llm_http import FakeEndpoint, chat_completion, error_reply
from workers.llm.openai import OpenAIChatAdapter

HI = [ChatMessage(role="human", content="Hi")]
TOOL = ToolDefinition(name="lookup", description="d", input_schema={"type": "object"})


def _adapter(endpoint: FakeEndpoint, model: str = "gpt-4o", **kwargs) -> OpenAIChatAdapter:
    return OpenAIChatAdapter(model, "k", client=endpoint.openai(), **kwargs)


async def test_transcript_is_sent_in_openai_form():
    endpoint = FakeEndpoint(chat_completion("ok"))
    await _adapter(endpoint).ainvoke(
        [
            ChatMessage(role="system", content="sys"),
            ChatMessage(role="human", content="hi"),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[ToolCall(name="lookup", args={"q": "é"}, id="a1")],
            ),
            ChatMessage(role="tool", content="result", tool_call_id="a1", name="lookup"),
            ChatMessage(role="assistant", content="done"),
        ]
    )
    assert endpoint.paths == ["/v1/chat/completions"]
    assert endpoint.body["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "a1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": '{"q": "é"}'},
                }
            ],
        },
        {"role": "tool", "content": "result", "tool_call_id": "a1"},
        {"role": "assistant", "content": "done"},
    ]


async def test_text_and_usage_are_returned():
    response = await _adapter(FakeEndpoint(chat_completion("Hello"))).ainvoke(HI)
    assert (response.content, response.tool_calls, response.finish) == ("Hello", [], "complete")
    assert response.usage is not None
    assert response.usage.model_dump() == {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "model_id": "gpt-4o-2024",
        "details": {"cache_read_tokens": 3, "reasoning_tokens": 2},
    }


async def test_a_server_that_reports_no_usage_is_accepted():
    reply = httpx2.Response(
        200,
        json={
            "model": "llama",
            "choices": [{"finish_reason": "stop", "message": {"content": "Hello"}}],
        },
    )
    response = await _adapter(FakeEndpoint(reply)).ainvoke(HI)
    assert response.content == "Hello"
    assert response.usage is not None
    assert response.usage.total_tokens == 0


async def test_list_content_from_local_servers_is_joined():
    blocks = [{"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"}]
    response = await _adapter(FakeEndpoint(chat_completion(blocks))).ainvoke(HI)
    assert response.content == "a\nb"


@pytest.mark.parametrize("arguments", ['{"q": 1}', {"q": 1}])
async def test_tool_calls_are_parsed(arguments):
    endpoint = FakeEndpoint(chat_completion(tool_calls=[("lookup", arguments, "c1")]))
    response = await _adapter(endpoint).bind_tools([TOOL]).ainvoke(HI)
    assert response.content is None
    assert response.tool_calls == [ToolCall(name="lookup", args={"q": 1}, id="c1")]


@pytest.mark.parametrize("arguments", ['{"q": ', "[1]"])
async def test_unreadable_arguments_are_reported_on_the_call(arguments):
    endpoint = FakeEndpoint(chat_completion(tool_calls=[("lookup", arguments, "c1")]))
    (call,) = (await _adapter(endpoint).ainvoke(HI)).tool_calls
    assert call.args == {}
    assert call.args_error


@pytest.mark.parametrize(
    ("reply", "finish"),
    [
        (chat_completion("cut", finish_reason="length"), "truncated"),
        (chat_completion(None, finish_reason="content_filter"), "refused"),
        (chat_completion(None, refusal="I can't"), "refused"),
    ],
)
async def test_unfinished_answers_are_marked(reply, finish):
    assert (await _adapter(FakeEndpoint(reply)).ainvoke(HI)).finish == finish


async def test_bind_tools_leaves_the_original_adapter_alone():
    endpoint = FakeEndpoint(chat_completion("a"), chat_completion("b"))
    adapter = _adapter(endpoint)
    await adapter.bind_tools([TOOL]).ainvoke(HI)
    await adapter.ainvoke(HI)
    bound, plain = endpoint.bodies
    assert [tool["function"]["name"] for tool in bound["tools"]] == ["lookup"]
    assert "tools" not in plain


async def test_completion_cap_is_sent_only_when_set():
    endpoint = FakeEndpoint(chat_completion("a"), chat_completion("b"))
    await _adapter(endpoint, max_tokens=99).bind_tools([TOOL]).ainvoke(HI)
    await _adapter(endpoint).ainvoke(HI)
    capped, uncapped = endpoint.bodies
    assert capped["max_completion_tokens"] == 99
    assert "max_completion_tokens" not in uncapped


@pytest.mark.parametrize(
    ("model", "configured", "sent"),
    [
        ("gpt-4o", None, 0.0),
        ("gpt-4o", 0.7, 0.7),
        ("llama3", None, 0.0),
        ("gpt-5-chat-latest", None, 0.0),
        ("gpt-5.4-mini", None, None),
        ("o3", None, None),
        # An explicit setting is never dropped silently; the provider reports it if wrong.
        ("gpt-5.4-mini", 0.5, 0.5),
    ],
)
async def test_temperature(model, configured, sent):
    endpoint = FakeEndpoint(chat_completion("a"))
    await _adapter(endpoint, model, temperature=configured).ainvoke(HI)
    assert endpoint.body.get("temperature") == sent


async def test_ainvoke_json_sends_a_strict_schema_and_no_tools():
    endpoint = FakeEndpoint(chat_completion('{"a": "x", "b": null}'))
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
        "required": ["a"],
    }
    response = await _adapter(endpoint).bind_tools([TOOL]).ainvoke_json(HI, schema)
    assert response is not None
    assert response.content == '{"a": "x", "b": null}'
    assert "tools" not in endpoint.body
    json_schema = endpoint.body["response_format"]["json_schema"]
    assert json_schema["strict"] is True
    assert json_schema["schema"] == {
        "type": "object",
        "properties": {"a": {"type": "string"}, "b": {"type": ["integer", "null"]}},
        "required": ["a", "b"],
        "additionalProperties": False,
    }


async def test_ainvoke_json_declines_an_open_schema_without_a_request():
    endpoint = FakeEndpoint()
    assert await _adapter(endpoint).ainvoke_json(HI, {"type": "object"}) is None
    assert endpoint.bodies == []


async def test_provider_errors_are_raised():
    with pytest.raises(openai.RateLimitError):
        await _adapter(FakeEndpoint(error_reply(429))).ainvoke(HI)
