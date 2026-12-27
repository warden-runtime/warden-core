"""Azure adapter: request options, and the opt-in Responses API."""

from typing import Any

import httpx2
import pytest
from common.llm import ChatMessage, ToolCall, ToolDefinition
from tests.fake_llm_http import FakeEndpoint, chat_completion
from workers.llm.azure import AzureChatAdapter

HI = [ChatMessage(role="human", content="Hi")]
TOOL = ToolDefinition(name="lookup", description="d", input_schema={"type": "object"})


def _adapter(endpoint: FakeEndpoint, **kwargs) -> AzureChatAdapter:
    return AzureChatAdapter(
        "dep", "k", azure_endpoint="https://x.openai.azure.com", client=endpoint.openai(), **kwargs
    )


def _responses_reply(*output: dict[str, Any], **fields: Any) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "r",
            "object": "response",
            "model": "dep",
            "status": "completed",
            "output": list(output),
            "usage": {
                "input_tokens": 10,
                "output_tokens": 5,
                "total_tokens": 15,
                "input_tokens_details": {"cached_tokens": 3},
                "output_tokens_details": {"reasoning_tokens": 2},
            },
            **fields,
        },
    )


def _text_item(text: str) -> dict[str, Any]:
    part = {"type": "output_text", "text": text, "annotations": []}
    return {"type": "message", "id": "m", "role": "assistant", "content": [part]}


@pytest.fixture
def responses_api(monkeypatch):
    monkeypatch.setenv("WARDEN_AZURE_USE_RESPONSES_API", "1")


async def test_chat_completions_by_default_with_cap_and_cache_retention(monkeypatch):
    monkeypatch.delenv("WARDEN_AZURE_USE_RESPONSES_API", raising=False)
    monkeypatch.setenv("WARDEN_AZURE_PROMPT_CACHE_RETENTION", "24h")
    endpoint = FakeEndpoint(chat_completion("ok"))
    await _adapter(endpoint, max_tokens=99).ainvoke(HI)
    assert endpoint.paths == ["/v1/chat/completions"]
    assert endpoint.body["prompt_cache_retention"] == "24h"
    assert endpoint.body["max_completion_tokens"] == 99


async def test_invalid_cache_retention_is_ignored(monkeypatch):
    monkeypatch.setenv("WARDEN_AZURE_PROMPT_CACHE_RETENTION", "forever")
    endpoint = FakeEndpoint(chat_completion("ok"))
    await _adapter(endpoint).ainvoke(HI)
    assert "prompt_cache_retention" not in endpoint.body


async def test_responses_api_round_trip(responses_api):
    call = {"type": "function_call", "call_id": "c1", "name": "lookup", "arguments": '{"q": 1}'}
    endpoint = FakeEndpoint(_responses_reply(_text_item("thinking"), call))
    transcript = [
        ChatMessage(role="system", content="sys"),
        *HI,
        ChatMessage(role="assistant", content="", tool_calls=[ToolCall(name="lookup", id="a1")]),
        ChatMessage(role="tool", content="result", tool_call_id="a1"),
    ]
    response = await _adapter(endpoint, max_tokens=99).bind_tools([TOOL]).ainvoke(transcript)

    assert endpoint.paths == ["/v1/responses"]
    assert endpoint.body["max_output_tokens"] == 99
    assert endpoint.body["input"] == [
        {"type": "message", "role": "system", "content": "sys"},
        {"type": "message", "role": "user", "content": "Hi"},
        {"type": "function_call", "call_id": "a1", "name": "lookup", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "a1", "output": "result"},
    ]
    (tool,) = endpoint.body["tools"]
    assert (tool["name"], tool["strict"]) == ("lookup", False)

    assert response.content == "thinking"
    assert response.tool_calls == [ToolCall(name="lookup", args={"q": 1}, id="c1")]
    assert response.usage is not None
    assert response.usage.total_tokens == 15
    assert response.usage.details == {"cache_read_tokens": 3, "reasoning_tokens": 2}


async def test_responses_api_json_schema(responses_api):
    endpoint = FakeEndpoint(_responses_reply(_text_item('{"a": "x"}')))
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    response = await _adapter(endpoint).ainvoke_json(HI, schema)
    assert response is not None
    assert response.content == '{"a": "x"}'
    assert endpoint.body["text"]["format"]["strict"] is True


@pytest.mark.parametrize(
    ("reason", "finish"),
    [("max_output_tokens", "truncated"), ("content_filter", "refused")],
)
async def test_responses_api_incomplete(responses_api, reason, finish):
    reply = _responses_reply(
        _text_item("cut"), status="incomplete", incomplete_details={"reason": reason}
    )
    assert (await _adapter(FakeEndpoint(reply)).ainvoke(HI)).finish == finish


async def test_responses_api_failure_is_raised(responses_api):
    reply = _responses_reply(status="failed", error={"code": "server_error", "message": "boom"})
    with pytest.raises(RuntimeError, match="boom"):
        await _adapter(FakeEndpoint(reply)).ainvoke(HI)
