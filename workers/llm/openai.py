"""
OpenAI chat model adapter implementing the common ChatModelPort.
"""

import logging
from collections.abc import Sequence
from typing import Any

from common.llm import ChatMessage, ChatModelPort, ChatResponse, ToolDefinition
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from workers.llm.message_content import aimessage_to_chat_response, chat_message_to_langchain
from workers.llm.structured import SchemaBoundChatModel
from workers.llm.tool_schema import openai_tool

logger = logging.getLogger(__name__)


class OpenAIChatAdapter(ChatModelPort):
    """
    Chat model port implementation using OpenAI via LangChain.

    Holds a ChatOpenAI instance; bind_tools returns a new adapter wrapping
    the bound model. ainvoke accepts our ChatMessage list and returns ChatResponse.

    Prompt caching is automatic on supported models (identical prefix, ≥~1024
    tokens). This adapter does not force the Responses API or mutate message
    prefixes — keep system + tool schemas stable across ReAct turns (saga
    allowlists + per-step transcripts already do that).
    """

    def __init__(
        self,
        model_name: str,
        api_key: str,
        temperature: float = 0.0,
        *,
        base_url: str | None = None,
        max_tokens: int | None = None,
        _llm: Any = None,
    ) -> None:
        """
        Args:
            model_name: OpenAI model identifier (e.g. gpt-4o).
            api_key: OpenAI API key.
            temperature: Sampling temperature.
            base_url: Optional OpenAI-compatible API base (e.g. local Ollama/vLLM).
            max_tokens: Optional per-call completion cap.
            _llm: Optional pre-bound LLM (used by bind_tools).
        """
        self._base_url = base_url
        self._max_tokens = max_tokens
        self._llm: Any
        if _llm is not None:
            self._llm = _llm
        else:
            llm_kwargs: dict[str, Any] = {
                "api_key": api_key,
                "model": model_name,
                "temperature": temperature,
                "max_retries": 0,
            }
            if base_url:
                llm_kwargs["base_url"] = base_url
            if max_tokens is not None:
                llm_kwargs["max_tokens"] = max_tokens
            self._llm = ChatOpenAI(**llm_kwargs)

    def get_underlying_model(self) -> Any:
        """Return the underlying LangChain chat model (legacy agent integration)."""
        return self._llm

    def bind_tools(self, tools: Sequence[ToolDefinition]) -> "OpenAIChatAdapter":
        """
        Return a new adapter that uses the given tools when ainvoke is called.

        Args:
            tools: Tools the model may call (names, descriptions, JSON Schemas).

        Returns:
            New OpenAIChatAdapter wrapping the bound model.
        """
        bound = self._llm.bind_tools([openai_tool(tool) for tool in tools])
        llm_temperature = self._llm.temperature
        return OpenAIChatAdapter(
            model_name=self._llm.model_name or "",
            api_key=getattr(self._llm, "api_key", "") or "",
            temperature=0.0 if llm_temperature is None else float(llm_temperature),
            base_url=self._base_url,
            max_tokens=self._max_tokens,
            _llm=bound,
        )

    def bind_json_schema(self, schema: dict[str, Any]) -> SchemaBoundChatModel:
        return SchemaBoundChatModel(self, schema)

    async def ainvoke(self, messages: Sequence[ChatMessage]) -> ChatResponse:
        """
        Run the model on the given messages; return content and/or tool calls.

        Args:
            messages: Ordered list of chat messages (system, human, assistant, tool).

        Returns:
            ChatResponse with content and/or tool_calls.

        Raises:
            Exception: Re-raised after logging on LLM or conversion failure.
        """
        try:
            lc_messages = [chat_message_to_langchain(m) for m in messages]
            aimessage = await self._llm.ainvoke(lc_messages)
            if not isinstance(aimessage, AIMessage):
                logger.error("Unexpected response type: %s", type(aimessage), exc_info=False)
                raise TypeError(f"Expected AIMessage, got {type(aimessage)}")
            return aimessage_to_chat_response(aimessage)
        except Exception:
            logger.exception("OpenAI adapter ainvoke failed")
            raise
