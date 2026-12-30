"""Retry decorator for ChatModelPort implementations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

from common.config import get_settings
from common.llm import ChatMessage, ChatModelPort, ChatResponse, ToolDefinition
from common.retry import retry_async
from workers.llm.retry_policy import is_transient_llm_error, suggested_retry_delay_s

T = TypeVar("T")


@dataclass(frozen=True)
class LlmRetryPolicy:
    """Retry policy applied around ChatModelPort calls."""

    max_attempts: int
    base_delay_s: float
    max_delay_s: float
    is_retryable: Callable[[BaseException], bool] = field(default=is_transient_llm_error)
    suggested_delay_s: Callable[[BaseException], float | None] = field(
        default=suggested_retry_delay_s,
    )


class RetryingChatModelPort(ChatModelPort):
    """Decorator that retries transient failures, also after bind_tools."""

    def __init__(self, inner: ChatModelPort, policy: LlmRetryPolicy) -> None:
        self._inner = inner
        self._policy = policy

    def bind_tools(self, tools: Sequence[ToolDefinition]) -> RetryingChatModelPort:
        return RetryingChatModelPort(self._inner.bind_tools(tools), self._policy)

    async def ainvoke(self, messages: Sequence[ChatMessage]) -> ChatResponse:
        return await self._with_retry(lambda: self._inner.ainvoke(messages))

    async def ainvoke_json(
        self, messages: Sequence[ChatMessage], schema: dict[str, Any]
    ) -> ChatResponse | None:
        return await self._with_retry(lambda: self._inner.ainvoke_json(messages, schema))

    async def _with_retry(self, call: Callable[[], Awaitable[T]]) -> T:
        return await retry_async(
            call,
            is_retryable=self._policy.is_retryable,
            max_attempts=self._policy.max_attempts,
            base_delay_s=self._policy.base_delay_s,
            max_delay_s=self._policy.max_delay_s,
            suggested_delay_s=self._policy.suggested_delay_s,
        )


def llm_retry_policy_from_settings() -> LlmRetryPolicy:
    """Build retry policy from application settings."""
    settings = get_settings()
    return LlmRetryPolicy(
        max_attempts=settings.llm_retry_max_attempts,
        base_delay_s=settings.llm_retry_base_delay_s,
        max_delay_s=settings.llm_retry_max_delay_s,
    )


def wrap_llm_with_retry(
    llm: ChatModelPort,
    policy: LlmRetryPolicy | None = None,
) -> ChatModelPort:
    """
    Wrap llm in RetryingChatModelPort when retry is enabled in settings.

    Returns the original port when retry is disabled or max_attempts is 1.
    """
    settings = get_settings()
    if not settings.llm_retry_enabled or settings.llm_retry_max_attempts <= 1:
        return llm
    resolved = policy if policy is not None else llm_retry_policy_from_settings()
    return RetryingChatModelPort(llm, resolved)
