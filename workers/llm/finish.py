"""Refuse to act on a model response that was cut off or declined."""

from __future__ import annotations

from typing import TYPE_CHECKING

from common.agent_adapter import ExecutionStepError
from common.error_details import build_step_error_details

if TYPE_CHECKING:
    from common.llm import ChatResponse

_PREVIEW_LEN = 500


def ensure_complete(response: ChatResponse) -> None:
    """Fail the step unless the model finished its answer.

    A truncated tool call can still parse, with arguments missing or cut short, so it must
    not run. Call this after recording ``response.usage``: these tokens are billed.
    """
    if response.finish == "complete":
        return
    if response.finish == "truncated":
        code = "MODEL_OUTPUT_TRUNCATED"
        message = (
            "The model hit its output or context limit before finishing. "
            "Raise max_completion_tokens or shorten the step."
        )
    else:
        code = "MODEL_REFUSED"
        message = "The model provider declined to answer this step."
    extra = {"response_preview": response.content[:_PREVIEW_LEN]} if response.content else {}
    raise ExecutionStepError(
        message, error_details=build_step_error_details(code=code, message=message, **extra)
    )
