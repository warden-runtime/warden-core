"""Fake provider endpoints: the real SDKs run, only the network is replaced."""

from __future__ import annotations

import json
from typing import Any

import httpx2
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI


class FakeEndpoint:
    """Answers requests from a list of replies and records the bodies it was sent."""

    def __init__(self, *replies: httpx2.Response) -> None:
        self._replies = list(replies)
        self.paths: list[str] = []
        self.bodies: list[dict[str, Any]] = []

    @property
    def body(self) -> dict[str, Any]:
        assert len(self.bodies) == 1
        return self.bodies[0]

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.paths.append(request.url.path)
        self.bodies.append(json.loads(request.content))
        return self._replies.pop(0)

    def _http_client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle))

    def openai(self) -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key="k",
            base_url="http://llm.test/v1",
            max_retries=0,
            http_client=self._http_client(),
        )

    def anthropic(self) -> AsyncAnthropic:
        return AsyncAnthropic(
            api_key="k", base_url="http://llm.test", max_retries=0, http_client=self._http_client()
        )


def error_reply(status: int, message: str = "nope", **headers: str) -> httpx2.Response:
    return httpx2.Response(status, json={"error": {"message": message}}, headers=headers)


def chat_completion(
    content: Any = None,
    *,
    tool_calls: list[tuple[str, Any, str]] | None = None,
    finish_reason: str = "stop",
    refusal: str | None = None,
) -> httpx2.Response:
    message: dict[str, Any] = {"role": "assistant", "content": content, "refusal": refusal}
    if tool_calls:
        message["tool_calls"] = [
            {"id": id_, "type": "function", "function": {"name": name, "arguments": arguments}}
            for name, arguments, id_ in tool_calls
        ]
    return httpx2.Response(
        200,
        json={
            "id": "c",
            "object": "chat.completion",
            "created": 1,
            "model": "gpt-4o-2024",
            "choices": [{"index": 0, "finish_reason": finish_reason, "message": message}],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
                "prompt_tokens_details": {"cached_tokens": 3},
                "completion_tokens_details": {"reasoning_tokens": 2},
            },
        },
    )


def _sse(events: list[dict[str, Any]]) -> httpx2.Response:
    text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx2.Response(200, text=text, headers={"content-type": "text/event-stream"})


def _message_start() -> dict[str, Any]:
    return {
        "type": "message_start",
        "message": {
            "id": "m",
            "type": "message",
            "role": "assistant",
            "model": "claude-test",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {
                "input_tokens": 10,
                "output_tokens": 1,
                "cache_read_input_tokens": 3,
                "cache_creation_input_tokens": 2,
            },
        },
    }


def claude_message(
    *texts: str,
    tool_calls: list[tuple[str, str, str]] | None = None,
    stop_reason: str = "end_turn",
    thinking: str | None = None,
) -> httpx2.Response:
    """A streamed Messages API reply; tool arguments are raw JSON text.

    ``thinking`` is the signature of a thinking block without text, as Claude sends it.
    """
    events = [_message_start()]
    blocks: list[tuple[dict[str, Any], dict[str, Any]]] = []
    if thinking is not None:
        blocks.append(
            (
                {"type": "thinking", "thinking": "", "signature": ""},
                {"type": "signature_delta", "signature": thinking},
            )
        )
    blocks += [
        ({"type": "text", "text": ""}, {"type": "text_delta", "text": text}) for text in texts
    ]
    blocks += [
        (
            {"type": "tool_use", "id": id_, "name": name, "input": {}},
            {"type": "input_json_delta", "partial_json": arguments},
        )
        for name, arguments, id_ in tool_calls or []
    ]
    for index, (block, delta) in enumerate(blocks):
        events += [
            {"type": "content_block_start", "index": index, "content_block": block},
            {"type": "content_block_delta", "index": index, "delta": delta},
            {"type": "content_block_stop", "index": index},
        ]
    events += [
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": 5, "output_tokens_details": {"thinking_tokens": 4}},
        },
        {"type": "message_stop"},
    ]
    return _sse(events)


def claude_stream_error(error_type: str) -> httpx2.Response:
    """HTTP 200, then a failure once streaming has begun."""
    error = {"type": "error", "error": {"type": error_type, "message": "mid-stream"}}
    return _sse([_message_start(), error])


def claude_cut_off_stream() -> httpx2.Response:
    return _sse([_message_start()])
