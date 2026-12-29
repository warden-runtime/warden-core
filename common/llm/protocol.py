"""
Port and DTOs for chat-model abstraction. No provider imports.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Literal, Self

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from collections.abc import Sequence


class ToolDefinition(BaseModel):
    """A tool as offered to a model: what it is called, what it does, what it accepts."""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)

    model_config = {"extra": "forbid", "frozen": True}


class ChatMessage(BaseModel):
    """Single message in a chat turn (system, human, assistant, or tool)."""

    role: Literal["system", "human", "assistant", "tool"]
    content: str
    tool_call_id: str | None = None
    name: str | None = None
    tool_calls: list[ToolCall] | None = None  # For assistant messages with tool invocations
    # ``ChatResponse.provider_content`` of the response this message records. Left out of dumps:
    # it repeats the fields above and means nothing outside the provider's API.
    provider_content: list[dict[str, Any]] | None = Field(default=None, exclude=True, repr=False)

    model_config = {"extra": "forbid"}


class ToolCall(BaseModel):
    """Single tool invocation request from the model."""

    name: str
    args: dict = Field(default_factory=dict)
    id: str = ""
    # Set when the model's arguments were not a JSON object; such a call must not run.
    args_error: str | None = None


class TokenUsage(BaseModel):
    """Provider-reported token counts for one chat-model invocation.

    ``prompt_tokens`` includes tokens read from or written to a prompt cache. Provider extras
    (cache read/write, reasoning tokens, …) live in ``details`` so the wire/DB
    shape can grow without schema migrations.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    model_id: str | None = None
    details: dict[str, int] = Field(default_factory=dict)

    model_config = {"extra": "forbid"}


class ChatResponse(BaseModel):
    """Response from a chat model: content and/or tool calls.

    ``finish`` is ``complete`` unless the model hit its token limit (``truncated``) or the
    provider declined to answer (``refused``). Do not act on the content or tool calls of
    a response that is not complete.

    ``provider_content`` is set when the provider needs its answer back exactly as it gave it,
    for example with Claude's thinking. Copy it to the ``ChatMessage`` that records the
    response, and do not change earlier messages after that.
    """

    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: TokenUsage | None = None
    finish: Literal["complete", "truncated", "refused"] = "complete"
    provider_content: list[dict[str, Any]] | None = Field(default=None, exclude=True, repr=False)

    model_config = {"extra": "forbid"}


class ChatModelPort(ABC):
    """Port for chat models. Implementations live in workers (e.g. OpenAI adapter)."""

    @abstractmethod
    def bind_tools(self, tools: Sequence[ToolDefinition]) -> Self:
        """Return a new port instance that will use these tools when ainvoke is called.

        Args:
            tools: Tool definitions the model may call.

        Returns:
            A new ChatModelPort instance (or Self) with tools bound.
        """
        ...

    @abstractmethod
    async def ainvoke(self, messages: Sequence[ChatMessage]) -> ChatResponse:
        """Run the model on the given messages; return content and/or tool calls.

        Args:
            messages: Ordered sequence of chat messages (system, human, assistant, tool).

        Returns:
            ChatResponse with content and/or tool_calls.
        """
        ...

    async def ainvoke_json(
        self, messages: Sequence[ChatMessage], schema: dict[str, Any]
    ) -> ChatResponse | None:
        """Answer with JSON that the provider itself constrains to ``schema``.

        Returns None when the provider cannot do that for this schema; the caller then asks
        for JSON in the prompt. The answer still needs validating: providers do not enforce
        every keyword, and may return null for an optional property. Bound tools are not used.
        """
        return None
