"""Unit tests for the agent adapter port and DTOs."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from common.agent_adapter import (
    CompensationResult,
    ExecutionStepError,
    StepResult,
)
from common.error_codes import ErrorCode
from workers.adapter_resolver import resolve_adapter
from workers.adapters.builtin import BuiltinAdapter


def test_step_result_output():
    """StepResult accepts output dict (e.g. results + summary)."""
    result = StepResult(
        output={"data": {"results": [{"tool": "t1", "output": "ok"}], "summary": "Done."}},
    )
    assert result.output["data"]["results"] == [{"tool": "t1", "output": "ok"}]
    assert result.output["data"]["summary"] == "Done."


def test_step_result_defaults():
    """StepResult defaults to empty dict."""
    result = StepResult()
    assert result.output == {}


def test_compensation_result_output():
    """CompensationResult accepts output dict."""
    result = CompensationResult(output={"rolled_back": True})
    assert result.output == {"rolled_back": True}


def test_execution_step_error_keeps_code_and_details_apart():
    """The code is a field of its own; details hold the message and context."""
    err = ExecutionStepError(
        "Tool failed",
        code=ErrorCode.TOOL_INVOKE_FAILED,
        tool="get_weather",
        error_details={"attempts": 2},
    )
    assert str(err) == "Tool failed"
    assert err.code is ErrorCode.TOOL_INVOKE_FAILED
    assert err.error_details == {"message": "Tool failed", "attempts": 2, "tool": "get_weather"}


def test_execution_step_error_defaults():
    err = ExecutionStepError("Oops")
    assert err.code is ErrorCode.STEP_FAILED
    assert err.error_details == {"message": "Oops"}


def test_resolve_adapter_returns_builtin_adapter():
    """resolve_adapter returns BuiltinAdapter when adapter is builtin or missing."""
    worker_def = MagicMock()
    worker_def.adapter = "builtin"
    worker_def.agent = None
    secret = MagicMock()
    secret.api_key = "sk-fake"
    port = resolve_adapter(worker_definition=worker_def, secret=secret)
    assert isinstance(port, BuiltinAdapter)


def test_resolve_adapter_defaults_to_builtin_when_adapter_missing():
    """resolve_adapter defaults to builtin when worker_definition has no adapter attr."""
    worker_def = SimpleNamespace(
        model_provider="openai",
        model_name="gpt-4o",
        system_prompt="Hi",
        tool_sources=[],
    )
    secret = SimpleNamespace(api_key="sk-fake")
    port = resolve_adapter(worker_definition=worker_def, secret=secret)
    assert isinstance(port, BuiltinAdapter)


def test_resolve_adapter_raises_for_unknown_adapter():
    """resolve_adapter raises ValueError for unknown adapter name."""
    worker_def = SimpleNamespace(adapter="unknown")
    secret = SimpleNamespace(api_key="sk-fake")
    with pytest.raises(ValueError, match="Unknown adapter"):
        resolve_adapter(worker_definition=worker_def, secret=secret)
