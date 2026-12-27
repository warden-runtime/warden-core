"""What the SDK-backed chat adapters share."""

from __future__ import annotations

import copy
import json
import logging
from abc import abstractmethod
from typing import TYPE_CHECKING, Any, Self

from common.execution_timing import clamp_nonneg
from common.llm import ChatMessage, ChatModelPort, ChatResponse, TokenUsage, ToolCall
from workers.llm.context_overflow import context_overflow_error, is_context_overflow
from workers.llm.output_schema import closed_schema

if TYPE_CHECKING:
    from collections.abc import Sequence

    from common.llm import ToolDefinition

logger = logging.getLogger(__name__)


class SdkChatAdapter(ChatModelPort):
    """Tool binding and error logging around one provider SDK call."""

    provider_label: str
    # Strict modes differ: OpenAI wants every property listed as required, Anthropic does not.
    json_requires_all_properties = False

    def __init__(self, model_name: str) -> None:
        self._model_name = model_name
        self._tools: tuple[ToolDefinition, ...] = ()

    def bind_tools(self, tools: Sequence[ToolDefinition]) -> Self:
        bound = copy.copy(self)
        bound._tools = tuple(tools)
        return bound

    async def ainvoke(self, messages: Sequence[ChatMessage]) -> ChatResponse:
        return await self._logged_request(messages, None)

    async def ainvoke_json(
        self, messages: Sequence[ChatMessage], schema: dict[str, Any]
    ) -> ChatResponse | None:
        closed = closed_schema(schema, require_all=self.json_requires_all_properties)
        if closed is None:
            return None
        return await self._logged_request(messages, closed)

    async def _logged_request(
        self, messages: Sequence[ChatMessage], schema: dict[str, Any] | None
    ) -> ChatResponse:
        try:
            return await self._request(messages, schema)
        except Exception as exc:
            if is_context_overflow(exc):
                raise context_overflow_error(exc) from exc
            logger.exception("%s request failed", self.provider_label)
            raise

    @abstractmethod
    async def _request(
        self, messages: Sequence[ChatMessage], schema: dict[str, Any] | None
    ) -> ChatResponse:
        """Send one request; ``schema`` constrains the answer and excludes tools."""


def joined_text(parts: Sequence[str | None]) -> str | None:
    """Join the non-blank text parts of a response; None when there is no text."""
    return "\n".join(part for part in parts if part and part.strip()).strip() or None


def parsed_tool_call(*, name: str, arguments: Any, call_id: str | None) -> ToolCall:
    """Build a ToolCall, recording unusable arguments instead of dropping the call."""
    args, error = arguments, None
    if isinstance(arguments, str):
        try:
            args = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError as exc:
            error = f"arguments are not valid JSON ({exc})"
    if error is None and args is None:
        args = {}
    if error is None and not isinstance(args, dict):
        error = "arguments are not a JSON object"
    return ToolCall(
        name=name,
        args=args if error is None else {},
        id=call_id or "",
        args_error=error,
    )


def token_usage(
    *,
    model_id: str | None,
    prompt: int | None,
    completion: int | None,
    total: int | None = None,
    **details: int | None,
) -> TokenUsage:
    prompt_tokens = clamp_nonneg(prompt or 0)
    completion_tokens = clamp_nonneg(completion or 0)
    return TokenUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=clamp_nonneg(total or 0) or prompt_tokens + completion_tokens,
        model_id=model_id or None,
        details={key: value for key, value in details.items() if value and value > 0},
    )
