"""Tiered structured LLM completion for agent-adapter: simple reason steps."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from common.execution_timing import WorkerTimingAccumulator
    from common.execution_usage import WorkerUsageAccumulator

from common.agent_adapter import ExecutionStepError
from common.config import get_settings
from common.error_details import build_step_error_details
from common.execution_timing import elapsed_ms
from common.execution_usage import enforce_step_token_budget
from common.governance import admit_and_validate
from common.llm import ChatMessage, ChatModelPort, ChatResponse
from workers.adapters.simple_schema import resolve_effective_schema
from workers.adapters.state_utils import parse_json_object_from_assistant_text
from workers.llm.finish import ensure_complete
from workers.llm.output_schema import drop_absent_nulls

logger = logging.getLogger(__name__)

_JSON_MODE_SYSTEM_APPENDIX = (
    "\n\nRespond with a single JSON object matching the required output schema. "
    "Do not include markdown fences or prose outside the JSON object."
)

_SCHEMA_RETRY_FEEDBACK = (
    "Your previous JSON failed output_schema validation. "
    "Fix it and respond with a single JSON object only.\n"
    "Validation error: {error}\n"
    "Required schema: {schema}"
)


_RESPONSE_PREVIEW_LEN = 500
# 500/501 included: local servers answer that when they cannot compile a grammar.
_REJECTED_REQUEST_STATUS = frozenset({400, 404, 415, 422, 500, 501})


def _raise_structured_output_failed(
    *,
    last_error: str | None,
    response_preview: str | None,
) -> NoReturn:
    message = last_error or "Model did not return valid structured JSON for this step."
    extra: dict[str, Any] = {"error": last_error or "structured_output_failed"}
    if response_preview:
        extra["response_preview"] = response_preview[:_RESPONSE_PREVIEW_LEN]
    raise ExecutionStepError(
        message,
        error_details=build_step_error_details(
            code="structured_output_failed",
            message=message,
            **extra,
        ),
    )


def _raise_empty_structured_result() -> NoReturn:
    message = "Structured step output must be a non-empty JSON object."
    raise ExecutionStepError(
        message,
        error_details=build_step_error_details(
            code="empty_structured_result",
            message=message,
            error="empty_structured_result",
        ),
    )


def _raise_schema_validation_failed(exc: Exception) -> NoReturn:
    logger.exception("Structured step output schema validation failed: %s", exc)
    message = str(exc)
    raise ExecutionStepError(
        message,
        error_details=build_step_error_details(
            code="OUTPUT_SCHEMA_VALIDATION_FAILED",
            message=message,
            error=message,
            validation="output_schema",
        ),
    ) from exc


def _schema_retry_max_attempts() -> int:
    settings = get_settings()
    if not settings.llm_schema_retry_enabled:
        return 1
    return settings.llm_schema_retry_max_attempts


def _append_schema_validation_feedback(
    messages: list[ChatMessage],
    *,
    bad_payload: dict[str, Any],
    error: Exception,
    schema: dict[str, Any],
) -> list[ChatMessage]:
    feedback = _SCHEMA_RETRY_FEEDBACK.format(
        error=error,
        schema=json.dumps(schema, ensure_ascii=False),
    )
    return [
        *messages,
        ChatMessage(role="assistant", content=json.dumps(bad_payload, ensure_ascii=False)),
        ChatMessage(role="human", content=feedback),
    ]


@dataclass(frozen=True)
class _CallAccounting:
    """Charges each model call to the step; a fallback means two calls."""

    timing_acc: WorkerTimingAccumulator | None
    usage_acc: WorkerUsageAccumulator | None
    max_step_tokens: int | None

    async def run(self, call: Awaitable[ChatResponse | None]) -> ChatResponse | None:
        start = time.perf_counter()
        try:
            response = await call
        finally:
            if self.timing_acc is not None:
                self.timing_acc.add_ms("llm_ms", elapsed_ms(start))
        if response is None:
            return None
        if self.usage_acc is not None:
            self.usage_acc.add(response.usage)
            enforce_step_token_budget(self.usage_acc, self.max_step_tokens)
        ensure_complete(response)
        return response


def _provider_rejected_request(exc: Exception) -> bool:
    """The provider answered, but not to this request; asking in the prompt may work."""
    return getattr(exc, "status_code", None) in _REJECTED_REQUEST_STATUS


async def _native_payload(
    llm: ChatModelPort,
    messages: list[ChatMessage],
    schema: dict[str, Any],
    accounting: _CallAccounting,
) -> dict[str, Any] | None:
    try:
        response = await accounting.run(llm.ainvoke_json(messages, schema))
    except Exception as exc:
        if not _provider_rejected_request(exc):
            raise
        logger.warning("Native structured output rejected; asking for JSON instead: %s", exc)
        return None
    if response is None:
        return None
    payload = parse_json_object_from_assistant_text(response.content or "")
    return drop_absent_nulls(payload, schema) if payload is not None else None


async def _structured_completion_attempt(
    llm: ChatModelPort,
    messages: list[ChatMessage],
    schema: dict[str, Any],
    accounting: _CallAccounting,
) -> dict[str, Any]:
    """One native→json-mode attempt; raises on unparseable or empty payload."""
    payload = await _native_payload(llm, messages, schema, accounting)
    if payload is None:
        response = await accounting.run(
            llm.ainvoke(_append_json_mode_instruction(messages, schema))
        )
        content = (response.content if response else None) or ""
        payload = parse_json_object_from_assistant_text(content)
        if payload is None:
            _raise_structured_output_failed(
                last_error="model response was not parseable JSON",
                response_preview=content or None,
            )
    if not payload:
        _raise_empty_structured_result()
    return payload


def _admit_structured_or_feedback(
    *,
    payload: dict[str, Any],
    schema: dict[str, Any],
    messages: list[ChatMessage],
    attempt: int,
    max_attempts: int,
) -> dict[str, Any] | list[ChatMessage]:
    """Return admitted payload, or an updated message list for soft-retry."""
    try:
        return admit_and_validate(payload, schema, "step output (structured)")
    except Exception as exc:
        if attempt >= max_attempts:
            _raise_schema_validation_failed(exc)
        logger.info(
            "Structured output schema validation failed (attempt %s/%s); soft-retrying",
            attempt,
            max_attempts,
        )
        return _append_schema_validation_feedback(
            messages,
            bad_payload=payload,
            error=exc,
            schema=schema,
        )


async def invoke_structured_output(
    llm: ChatModelPort,
    messages: list[ChatMessage],
    schema: dict[str, Any],
    *,
    timing_acc: WorkerTimingAccumulator | None = None,
    usage_acc: WorkerUsageAccumulator | None = None,
    max_step_tokens: int | None = None,
) -> dict[str, Any]:
    """Run tiered structured completion and return a validated business dict.

    On ``OUTPUT_SCHEMA_VALIDATION_FAILED``, optionally re-invokes with validation
    feedback (see ``WARDEN_LLM_SCHEMA_RETRY_*``). Distinct from transient provider
    retries, which the port handles.
    """
    working = list(messages)
    max_attempts = _schema_retry_max_attempts()
    accounting = _CallAccounting(timing_acc, usage_acc, max_step_tokens)

    for attempt in range(1, max_attempts + 1):
        payload = await _structured_completion_attempt(
            llm,
            working,
            schema,
            accounting,
        )
        outcome = _admit_structured_or_feedback(
            payload=payload,
            schema=schema,
            messages=working,
            attempt=attempt,
            max_attempts=max_attempts,
        )
        if isinstance(outcome, dict):
            return outcome
        working = outcome

    _raise_schema_validation_failed(RuntimeError("schema soft-retry loop exhausted"))


def _append_json_mode_instruction(
    messages: list[ChatMessage],
    schema: dict[str, Any],
) -> list[ChatMessage]:
    schema_hint = json.dumps(schema, ensure_ascii=False)
    appendix = f"{_JSON_MODE_SYSTEM_APPENDIX}\nRequired schema: {schema_hint}"
    out: list[ChatMessage] = []
    system_seen = False
    for msg in messages:
        if msg.role == "system" and not system_seen:
            out.append(ChatMessage(role="system", content=f"{msg.content}{appendix}"))
            system_seen = True
        else:
            out.append(msg)
    if not system_seen:
        out.insert(0, ChatMessage(role="system", content=appendix.strip()))
    return out


__all__ = [
    "invoke_structured_output",
    "resolve_effective_schema",
]
