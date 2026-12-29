"""Anthropic chat adapter: the Messages API through the official SDK."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from anthropic import AsyncAnthropic
from common.llm import ChatMessage, ChatResponse, TokenUsage
from workers.llm.base import SdkChatAdapter, joined_text, parsed_tool_call, token_usage
from workers.llm.tool_schema import anthropic_tool

if TYPE_CHECKING:
    from collections.abc import Sequence

    from anthropic.types import Message
    from common.llm import ToolDefinition

# Anthropic prompt caching: 5m ephemeral (default TTL). Always on for tool loops.
_CACHE_CONTROL: dict[str, str] = {"type": "ephemeral", "ttl": "5m"}
# The API requires a cap. Thinking counts towards it, so leave room.
DEFAULT_MAX_TOKENS = 32_000
_TRUNCATED = frozenset({"max_tokens", "model_context_window_exceeded"})
_THINKING = frozenset({"thinking", "redacted_thinking"})


def _anthropic_tools(tools: Sequence[ToolDefinition]) -> list[dict[str, Any]]:
    """Convert tools, with cache_control on the last so the whole block is cacheable."""
    converted = [anthropic_tool(tool) for tool in tools]
    if converted:
        converted[-1]["cache_control"] = dict(_CACHE_CONTROL)
    return converted


def _text_blocks(text: str) -> list[dict[str, Any]]:
    """The API refuses blank text blocks."""
    return [{"type": "text", "text": text}] if text.strip() else []


def _content_blocks(msg: ChatMessage) -> list[dict[str, Any]]:
    if msg.provider_content is not None:
        return list(msg.provider_content)
    if msg.role == "tool":
        return [
            {"type": "tool_result", "tool_use_id": msg.tool_call_id or "", "content": msg.content}
        ]
    return _text_blocks(msg.content) + [
        {"type": "tool_use", "id": call.id, "name": call.name, "input": call.args}
        for call in msg.tool_calls or []
    ]


def _system_and_turns(
    messages: Sequence[ChatMessage],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split off the system prompt and merge neighbours with the same role.

    Merging matters for tool results: all results of one turn belong in one user message.
    """
    system: list[dict[str, Any]] = []
    turns: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "system":
            system.extend(_text_blocks(msg.content))
            continue
        blocks = _content_blocks(msg)
        role = "assistant" if msg.role == "assistant" else "user"
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        elif blocks:
            turns.append({"role": role, "content": blocks})
    return system, turns


class AnthropicChatAdapter(SdkChatAdapter):
    """Claude models.

    Tool loops always use prompt caching (ephemeral, 5m TTL): the last tool and the system
    prompt get cache breakpoints, and top-level ``cache_control`` caches the growing
    message prefix across ReAct turns.

    There is no ``temperature``: the Claude API refuses sampling parameters.
    """

    provider_label = "Anthropic"

    def __init__(
        self,
        model_name: str,
        api_key: str,
        *,
        max_tokens: int | None = None,
        client: AsyncAnthropic | None = None,
    ) -> None:
        """
        Args:
            model_name: Anthropic model identifier.
            api_key: Anthropic API key.
            max_tokens: Per-call completion cap; None uses ``DEFAULT_MAX_TOKENS``.
            client: SDK client to use instead of building one.
        """
        super().__init__(model_name)
        self._max_tokens = max_tokens if max_tokens is not None else DEFAULT_MAX_TOKENS
        # Retries live in wrap_llm_with_retry; do not stack the SDK's own.
        self._client = client or AsyncAnthropic(api_key=api_key, max_retries=0)

    async def _request(
        self, messages: Sequence[ChatMessage], schema: dict[str, Any] | None
    ) -> ChatResponse:
        system, turns = _system_and_turns(messages)
        params: dict[str, Any] = {
            "model": self._model_name,
            "max_tokens": self._max_tokens,
            "messages": turns,
        }
        if schema is not None:
            # One-shot answer: writing it to the cache would cost more than it saves.
            params["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
        else:
            params["cache_control"] = dict(_CACHE_CONTROL)
            if system:
                system[-1]["cache_control"] = dict(_CACHE_CONTROL)
            if self._tools:
                params["tools"] = _anthropic_tools(self._tools)
        if system:
            params["system"] = system
        # Streamed so that a long generation does not sit on an idle connection.
        message = None
        async with self._client.messages.stream(**params) as stream:
            async for event in stream:
                if event.type == "message_stop":
                    message = event.message
        if message is None:
            raise ConnectionError("the response stream ended before the message was complete")
        return _chat_response(message)


def _usage(message: Message) -> TokenUsage:
    usage = message.usage
    cache_read = usage.cache_read_input_tokens or 0
    cache_write = usage.cache_creation_input_tokens or 0
    details = usage.output_tokens_details
    return token_usage(
        model_id=message.model,
        # Anthropic reports cached input separately; Warden's prompt count is all of it.
        prompt=(usage.input_tokens or 0) + cache_read + cache_write,
        completion=usage.output_tokens,
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        reasoning_tokens=details.thinking_tokens if details else None,
    )


def _finish(message: Message) -> Literal["complete", "truncated", "refused"]:
    if message.stop_reason in _TRUNCATED:
        return "truncated"
    return "refused" if message.stop_reason == "refusal" else "complete"


def _content_to_send_back(message: Message) -> list[dict[str, Any]] | None:
    """The answer as Claude gave it, if it holds thinking.

    The API wants thinking back with the tool results, and rejects it when anything around it
    was changed, blank text included.
    """
    if not any(block.type in _THINKING for block in message.content):
        return None
    return [block.to_dict(mode="json") for block in message.content]


def _chat_response(message: Message) -> ChatResponse:
    if message.stop_reason == "schema_enforcement_failed":
        # The provider gave up on the schema; what it wrote is not usable.
        return ChatResponse(usage=_usage(message))
    return ChatResponse(
        content=joined_text([block.text for block in message.content if block.type == "text"]),
        tool_calls=[
            parsed_tool_call(name=block.name, arguments=block.input, call_id=block.id)
            for block in message.content
            if block.type == "tool_use"
        ],
        usage=_usage(message),
        finish=_finish(message),
        provider_content=_content_to_send_back(message),
    )
