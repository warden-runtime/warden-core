"""
Azure OpenAI / Microsoft Foundry chat model adapter (OpenAI-compatible v1 API).
"""

from __future__ import annotations

import logging
import os
import re
from typing import TYPE_CHECKING, Any

from workers.llm import openai_responses
from workers.llm.openai import OpenAIChatAdapter

if TYPE_CHECKING:
    from collections.abc import Sequence

    from common.llm import ChatMessage, ChatResponse
    from openai import AsyncOpenAI

logger = logging.getLogger(__name__)

_ENDPOINT_ENV = "AZURE_OPENAI_ENDPOINT"
_USE_RESPONSES_ENV = "WARDEN_AZURE_USE_RESPONSES_API"
_CACHE_RETENTION_ENV = "WARDEN_AZURE_PROMPT_CACHE_RETENTION"
# Foundry project portal URLs look like:
#   https://<resource>.services.ai.azure.com/api/projects/<project>
# Inference uses the sibling OpenAI-compatible path /openai/v1/ on the same host.
_PROJECT_PATH_RE = re.compile(r"/api/projects/[^/]+/?$", re.IGNORECASE)


def azure_v1_base_url(endpoint: str) -> str:
    """Build Foundry / Azure OpenAI-compatible v1 base URL from a resource endpoint.

    Accepts any of:
    - ``https://<resource>.openai.azure.com``
    - ``https://<resource>.services.ai.azure.com``
    - ``https://<resource>.services.ai.azure.com/openai/v1``
    - ``https://<resource>.services.ai.azure.com/api/projects/<project>`` (normalized)
    """
    root = (endpoint or "").strip().rstrip("/")
    if not root:
        raise ValueError(
            f"{_ENDPOINT_ENV} is required for provider: azure "
            "(e.g. https://YOUR-RESOURCE.services.ai.azure.com or "
            "https://YOUR-RESOURCE.openai.azure.com/)."
        )
    root = _PROJECT_PATH_RE.sub("", root).rstrip("/")
    if root.endswith("/openai/v1"):
        return root + "/"
    return f"{root}/openai/v1/"


def resolve_azure_endpoint() -> str:
    """Return AZURE_OPENAI_ENDPOINT or raise if unset/empty."""
    raw = os.environ.get(_ENDPOINT_ENV)
    endpoint = (raw or "").strip()
    if not endpoint:
        raise ValueError(
            f"{_ENDPOINT_ENV} is required for provider: azure "
            "(e.g. https://YOUR-RESOURCE.services.ai.azure.com or "
            "https://YOUR-RESOURCE.openai.azure.com/)."
        )
    return endpoint


def _env_flag_true(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _prompt_cache_retention_from_env() -> str | None:
    """Optional Azure prompt_cache_retention (``in_memory`` or ``24h``)."""
    raw = (os.environ.get(_CACHE_RETENTION_ENV) or "").strip()
    if not raw:
        return None
    if raw not in {"in_memory", "24h"}:
        logger.warning(
            "Ignoring invalid %s=%r (expected in_memory or 24h)",
            _CACHE_RETENTION_ENV,
            raw,
        )
        return None
    return raw


class AzureChatAdapter(OpenAIChatAdapter):
    """
    Azure OpenAI / Foundry through its OpenAI-compatible ``/openai/v1/`` endpoint.

    ``model_name`` is the Foundry **deployment name**. Endpoint comes from
    ``AZURE_OPENAI_ENDPOINT`` (or an explicit ``azure_endpoint`` argument).

    Chat Completions is the default: Azure prompt caching is automatic on identical
    prefixes and is well-proven there. The Responses API is opt-in via
    ``WARDEN_AZURE_USE_RESPONSES_API`` (some Azure deployments report weak or zero
    ``cached_tokens`` on it).
    """

    provider_label = "Azure OpenAI"

    def __init__(
        self,
        model_name: str,
        api_key: str,
        temperature: float | None = None,
        *,
        azure_endpoint: str | None = None,
        max_tokens: int | None = None,
        client: AsyncOpenAI | None = None,
    ) -> None:
        endpoint = azure_endpoint if azure_endpoint is not None else resolve_azure_endpoint()
        base_url = azure_v1_base_url(endpoint)
        super().__init__(
            model_name,
            api_key,
            temperature,
            base_url=base_url,
            max_tokens=max_tokens,
            client=client,
        )
        self._use_responses = _env_flag_true(_USE_RESPONSES_ENV)
        self._cache_retention = _prompt_cache_retention_from_env()
        logger.info(
            "Azure LLM: deployment=%s base_url=%s responses_api=%s prompt_cache_retention=%s",
            model_name,
            base_url,
            self._use_responses,
            self._cache_retention,
        )

    def _request_params(self) -> dict[str, Any]:
        params = super()._request_params()
        if self._cache_retention is not None:
            params["prompt_cache_retention"] = self._cache_retention
        return params

    async def _request(
        self, messages: Sequence[ChatMessage], schema: dict[str, Any] | None
    ) -> ChatResponse:
        if not self._use_responses:
            return await super()._request(messages, schema)
        params = self._request_params()
        params["input"] = openai_responses.input_items(messages)
        if self._max_tokens is not None:
            params["max_output_tokens"] = self._max_tokens
        if schema is not None:
            params["text"] = openai_responses.json_text_format(schema)
        elif self._tools:
            params["tools"] = [openai_responses.function_tool(tool) for tool in self._tools]
        return openai_responses.chat_response(await self._client.responses.create(**params))
