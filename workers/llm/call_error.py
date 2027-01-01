"""Turn a failed model call into a step error with a stable code."""

from __future__ import annotations

from typing import Any

from common.agent_adapter import ExecutionStepError
from common.error_codes import ErrorCode
from workers.llm.retry_policy import (
    http_status_from_exception,
    is_quota_exhausted,
    is_transient_llm_error,
)


def _error_code(exc: Exception, status: int | None) -> ErrorCode:
    if is_quota_exhausted(exc):
        return ErrorCode.MODEL_QUOTA_EXCEEDED
    if status in (401, 403):
        return ErrorCode.MODEL_AUTH_FAILED
    if status == 429:
        return ErrorCode.MODEL_RATE_LIMITED
    if is_transient_llm_error(exc) or (status is not None and status >= 500):
        return ErrorCode.MODEL_UNAVAILABLE
    if status is not None and status >= 400:
        return ErrorCode.MODEL_REQUEST_REJECTED
    return ErrorCode.REASON_STEP_ERROR


def reason_step_error(exc: Exception, *, phase: str) -> ExecutionStepError:
    """Describe an exception that ended a reason step, after any retries."""
    status = http_status_from_exception(exc)
    details: dict[str, Any] = {"phase": phase}
    if status is not None:
        details["http_status"] = status
    return ExecutionStepError(str(exc), code=_error_code(exc, status), error_details=details)
