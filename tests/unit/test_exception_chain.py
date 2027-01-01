"""ExceptionGroup flattening and ExecutionStepError unwrapping."""

from common.agent_adapter import ExecutionStepError
from common.error_codes import ErrorCode
from common.utils import format_exception_chain, unwrap_execution_step_error
from workers.logic import _describe_failure


def test_format_exception_chain_flattens_exception_group() -> None:
    inner = ValueError("pat missing")
    group = ExceptionGroup("task failed", [inner])
    assert "ValueError: pat missing" in format_exception_chain(group)


def test_unwrap_execution_step_error_from_group() -> None:
    step_error = ExecutionStepError(
        "mcp down",
        code=ErrorCode.MCP_UNAVAILABLE,
        error_details={"missing_tools": ["get_me"]},
    )
    group = ExceptionGroup("cleanup", [step_error])
    found = unwrap_execution_step_error(group)
    assert found is step_error


def test_describe_failure_prefers_nested_step_error() -> None:
    step_error = ExecutionStepError("mcp down", code=ErrorCode.MCP_UNAVAILABLE)
    group = ExceptionGroup("cleanup", [step_error])
    assert _describe_failure(group, generic_error_code=ErrorCode.STEP_FAILED) == (
        ErrorCode.MCP_UNAVAILABLE,
        {"message": "mcp down"},
    )


def test_describe_failure_never_reads_a_code_from_text() -> None:
    """Whatever an unknown error says, it gets the generic code."""
    code, details = _describe_failure(
        TimeoutError("TIMEOUT: deadline exceeded"), generic_error_code=ErrorCode.STEP_FAILED
    )
    assert code is ErrorCode.STEP_FAILED
    assert details == {"message": "TimeoutError: TIMEOUT: deadline exceeded"}
