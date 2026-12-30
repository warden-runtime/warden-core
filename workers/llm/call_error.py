"""Turn a failed model call into a step error with a stable code."""

from __future__ import annotations

from common.agent_adapter import ExecutionStepError
from common.error_details import build_step_error_details
from workers.llm.retry_policy import (
    http_status_from_exception,
    is_quota_exhausted,
    is_transient_llm_error,
)


def _error_code(exc: Exception, status: int | None) -> str:
    if is_quota_exhausted(exc):
        return "MODEL_QUOTA_EXCEEDED"
    if status in (401, 403):
        return "MODEL_AUTH_FAILED"
    if status == 429:
        return "MODEL_RATE_LIMITED"
    if is_transient_llm_error(exc) or (status is not None and status >= 500):
        return "MODEL_UNAVAILABLE"
    if status is not None and status >= 400:
        return "MODEL_REQUEST_REJECTED"
    return "REASON_STEP_ERROR"


def reason_step_error(exc: Exception, *, phase: str) -> ExecutionStepError:
    """Describe an exception that ended a reason step, after any retries."""
    message = str(exc)
    status = http_status_from_exception(exc)
    details = build_step_error_details(
        code=_error_code(exc, status), message=message, error=message, phase=phase
    )
    if status is not None:
        details["http_status"] = status
    return ExecutionStepError(message, error_details=details)
