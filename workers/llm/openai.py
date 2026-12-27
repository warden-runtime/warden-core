"""OpenAI chat adapter: Chat Completions through the official SDK."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Literal

from common.llm import ChatMessage, ChatResponse, TokenUsage, ToolCall
from openai import AsyncOpenAI
from workers.llm.base import SdkChatAdapter, joined_text, parsed_tool_call, token_usage
from workers.llm.tool_schema import openai_tool

if TYPE_CHECKING:
    from collections.abc import Sequence

    from openai.types.chat import ChatCompletion

# These models accept only the default temperature.
_FIXED_TEMPERATURE_RE = re.compile(r"(o\d|gpt-[5-9](?!.*chat))", re.IGNORECASE)
JSON_SCHEMA_NAME = "step_output"


def request_temperature(model_name: str, configured: float | None) -> float | None:
    """What the manifest says, else 0 where the model lets us choose."""
    if configured is not None:
        return configured
    return None if _FIXED_TEMPERATURE_RE.match(model_name) else 0.0


def function_arguments(call: ToolCall) -> str:
    return json.dumps(call.args, ensure_ascii=False)


def _message_param(msg: ChatMessage) -> dict[str, Any]:
    if msg.role == "tool":
        return {"role": "tool", "content": msg.content, "tool_call_id": msg.tool_call_id or ""}
    if msg.role == "assistant" and msg.tool_calls:
        return {
            "role": "assistant",
            "content": msg.content or None,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": function_arguments(call)},
                }
                for call in msg.tool_calls
            ],
        }
    return {"role": "user" if msg.role == "human" else msg.role, "content": msg.content}


def _content_text(content: Any) -> str | None:
    """Some OpenAI-compatible servers answer with a list of content blocks."""
    if isinstance(content, list):
        return joined_text(
            [
                block.get("text") if block.get("type", "text") == "text" else None
                for block in content
                if isinstance(block, dict)
            ]
        )
    return joined_text([content])


class OpenAIChatAdapter(SdkChatAdapter):
    """OpenAI, and any server that speaks its Chat Completions API.

    Prompt caching is automatic on supported models (identical prefix, ≥~1024 tokens):
    keep the system prompt and tool schemas stable across ReAct turns.
    """

    provider_label = "OpenAI"
    json_requires_all_properties = True

    def __init__(
        self,
        model_name: str,
        api_key: str,
        temperature: float | None = None,
        *,
        base_url: str | None = None,
        max_tokens: int | None = None,
        client: AsyncOpenAI | None = None,
    ) -> None:
        """
        Args:
            model_name: Model identifier (e.g. gpt-4o).
            api_key: API key.
            temperature: Sampling temperature; None uses 0, or the model's own default
                where the model does not allow a choice.
            base_url: OpenAI-compatible API base (e.g. local Ollama/vLLM).
            max_tokens: Per-call completion cap.
            client: SDK client to use instead of building one.
        """
        super().__init__(model_name)
        self._temperature = request_temperature(model_name, temperature)
        self._max_tokens = max_tokens
        # Retries live in wrap_llm_with_retry; do not stack the SDK's own.
        self._client = client or AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=0)

    def _request_params(self) -> dict[str, Any]:
        """Request fields shared by every call, whichever API it goes to."""
        params: dict[str, Any] = {"model": self._model_name}
        if self._temperature is not None:
            params["temperature"] = self._temperature
        return params

    async def _request(
        self, messages: Sequence[ChatMessage], schema: dict[str, Any] | None
    ) -> ChatResponse:
        params = self._request_params()
        params["messages"] = [_message_param(msg) for msg in messages]
        if self._max_tokens is not None:
            params["max_completion_tokens"] = self._max_tokens
        if schema is not None:
            params["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": JSON_SCHEMA_NAME, "schema": schema, "strict": True},
            }
        elif self._tools:
            params["tools"] = [openai_tool(tool) for tool in self._tools]
        return _chat_response(await self._client.chat.completions.create(**params))


def _finish(choice: Any) -> Literal["complete", "truncated", "refused"]:
    if choice.finish_reason == "length":
        return "truncated"
    if choice.finish_reason == "content_filter" or getattr(choice.message, "refusal", None):
        return "refused"
    return "complete"


def _usage(completion: ChatCompletion) -> TokenUsage:
    usage = completion.usage
    if usage is None:
        return token_usage(model_id=completion.model, prompt=0, completion=0)
    prompt_details = usage.prompt_tokens_details
    completion_details = usage.completion_tokens_details
    return token_usage(
        model_id=completion.model,
        prompt=usage.prompt_tokens,
        completion=usage.completion_tokens,
        total=usage.total_tokens,
        cache_read_tokens=prompt_details and prompt_details.cached_tokens,
        cache_write_tokens=prompt_details and prompt_details.cache_write_tokens,
        reasoning_tokens=completion_details and completion_details.reasoning_tokens,
    )


def _chat_response(completion: ChatCompletion) -> ChatResponse:
    if not completion.choices:
        raise ValueError("the model server returned no choices")
    choice = completion.choices[0]
    message = choice.message
    return ChatResponse(
        content=_content_text(message.content) or getattr(message, "refusal", None),
        tool_calls=[
            parsed_tool_call(
                name=call.function.name, arguments=call.function.arguments, call_id=call.id
            )
            for call in message.tool_calls or []
            if call.type != "custom"
        ],
        usage=_usage(completion),
        finish=_finish(choice),
    )
