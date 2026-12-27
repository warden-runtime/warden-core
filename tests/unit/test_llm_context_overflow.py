"""A conversation too long for the model fails the step with CONTEXT_OVERFLOW."""

import httpx2
import openai
import pytest
from common.agent_adapter import ExecutionStepError
from common.llm import ChatMessage
from tests.fake_llm_http import FakeEndpoint, error_reply
from workers.llm.anthropic import AnthropicChatAdapter
from workers.llm.openai import OpenAIChatAdapter
from workers.llm.structured import invoke_structured_output

HI = [ChatMessage(role="human", content="Hi")]
SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}


def _openai(endpoint: FakeEndpoint) -> OpenAIChatAdapter:
    return OpenAIChatAdapter("gpt-4o", "k", client=endpoint.openai())


def _code(exc_info: pytest.ExceptionInfo[ExecutionStepError]) -> str:
    return (exc_info.value.error_details or {})["code"]


async def test_openai_error_code():
    reply = httpx2.Response(
        400, json={"error": {"message": "too many", "code": "context_length_exceeded"}}
    )
    with pytest.raises(ExecutionStepError) as exc_info:
        await _openai(FakeEndpoint(reply)).ainvoke(HI)
    assert _code(exc_info) == "CONTEXT_OVERFLOW"


@pytest.mark.parametrize(
    "message",
    [
        "prompt is too long: 210000 tokens > 200000 maximum",
        "input length and `max_tokens` exceed context limit: 190000 + 32000 > 200000",
    ],
)
async def test_claude_messages(message):
    adapter = AnthropicChatAdapter(
        "claude-test", "k", client=FakeEndpoint(error_reply(400, message)).anthropic()
    )
    with pytest.raises(ExecutionStepError) as exc_info:
        await adapter.ainvoke(HI)
    assert _code(exc_info) == "CONTEXT_OVERFLOW"


@pytest.mark.parametrize(
    "message",
    [
        "This model's maximum context length is 8192 tokens. However, you requested 9000.",
        "the request exceeds the available context size",
    ],
)
async def test_local_server_messages(message):
    with pytest.raises(ExecutionStepError) as exc_info:
        await _openai(FakeEndpoint(error_reply(400, message))).ainvoke(HI)
    assert _code(exc_info) == "CONTEXT_OVERFLOW"


async def test_other_bad_requests_are_left_alone():
    with pytest.raises(openai.BadRequestError):
        await _openai(FakeEndpoint(error_reply(400, "invalid tool schema"))).ainvoke(HI)


async def test_structured_output_does_not_resend_an_oversized_request():
    endpoint = FakeEndpoint(error_reply(400, "prompt is too long"))
    with pytest.raises(ExecutionStepError) as exc_info:
        await invoke_structured_output(_openai(endpoint), HI, SCHEMA)
    assert _code(exc_info) == "CONTEXT_OVERFLOW"
    assert len(endpoint.bodies) == 1
