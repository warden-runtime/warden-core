"""
Factory for building chat model port implementations by provider.
"""

import logging
import os

from common.llm import ChatModelPort
from workers.llm.anthropic import AnthropicChatAdapter
from workers.llm.azure import AzureChatAdapter
from workers.llm.mock import MockChatAdapter
from workers.llm.openai import OpenAIChatAdapter
from workers.llm.retrying import wrap_llm_with_retry

logger = logging.getLogger(__name__)

_DEFAULT_LOCAL_BASE_URL = "http://localhost:11434/v1"
_LOCAL_API_KEY_PLACEHOLDER = "local-token-not-required"


def build_llm(
    provider: str,
    model_name: str,
    api_key: str,
    temperature: float | None = None,
    *,
    max_tokens: int | None = None,
) -> ChatModelPort:
    """
    Build a chat model port implementation for the given provider.

    Args:
        provider: Provider identifier (e.g. "openai", "local", "anthropic", "azure").
        model_name: Model name (e.g. gpt-4o) or Azure Foundry deployment name.
        api_key: Provider API key.
        temperature: Sampling temperature; None picks the adapter's default. Ignored for
            Anthropic, whose API refuses it.
        max_tokens: Optional per-call completion cap (provider max_tokens).

    Returns:
        ChatModelPort implementation (e.g. OpenAIChatAdapter, AnthropicChatAdapter).

    Raises:
        ValueError: If provider is not supported.
    """
    normalized = (provider or "").strip().lower()
    if normalized == "openai":
        return wrap_llm_with_retry(
            OpenAIChatAdapter(
                model_name=model_name,
                api_key=api_key,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        )
    if normalized == "local":
        base_url = os.environ.get("WARDEN_LOCAL_LLM_BASE_URL", _DEFAULT_LOCAL_BASE_URL).strip()
        resolved_key = (api_key or "").strip() or _LOCAL_API_KEY_PLACEHOLDER
        logger.info(
            "Initializing local OpenAI-compatible LLM: model=%s base_url=%s",
            model_name,
            base_url,
        )
        return wrap_llm_with_retry(
            OpenAIChatAdapter(
                model_name=model_name,
                api_key=resolved_key,
                temperature=temperature,
                base_url=base_url,
                max_tokens=max_tokens,
            )
        )
    if normalized == "mock":
        logger.info("Initializing mock LLM for demo: model=%s", model_name)
        return MockChatAdapter()
    if normalized == "anthropic":
        logger.info("Initializing Anthropic Claude LLM: model=%s", model_name)
        if temperature is not None:
            logger.warning("Ignoring temperature: the Claude API does not accept it")
        return wrap_llm_with_retry(
            AnthropicChatAdapter(
                model_name=model_name,
                api_key=api_key,
                max_tokens=max_tokens,
            )
        )
    if normalized == "azure":
        return wrap_llm_with_retry(
            AzureChatAdapter(
                model_name=model_name,
                api_key=api_key,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        )
    logger.error("Unknown LLM provider: %s", provider)
    raise ValueError(
        f"Unknown LLM provider: {provider!r}. Supported: openai, local, anthropic, azure, mock."
    )
