"""Recognise a request that does not fit the model's context window."""

from __future__ import annotations

import re

from common.agent_adapter import ExecutionStepError
from common.error_details import build_step_error_details

# Only OpenAI has an error code for this; Claude and local servers just say it in the message.
_OPENAI_CODE = "context_length_exceeded"
_MESSAGE_RE = re.compile(
    r"prompt is too long|(maximum|exceeds?)\b.{0,60}\bcontext (length|limit|size|window)",
    re.IGNORECASE | re.DOTALL,
)


def is_context_overflow(exc: Exception) -> bool:
    if getattr(exc, "status_code", None) not in (400, 413):
        return False
    return getattr(exc, "code", None) == _OPENAI_CODE or bool(_MESSAGE_RE.search(str(exc)))


def context_overflow_error(exc: Exception) -> ExecutionStepError:
    message = (
        "The step's conversation no longer fits the model's context window. "
        "Return less from its tools, lower max_turns, or split the step."
    )
    return ExecutionStepError(
        message,
        error_details=build_step_error_details(
            code="CONTEXT_OVERFLOW", message=message, provider_message=str(exc)[:500]
        ),
    )
