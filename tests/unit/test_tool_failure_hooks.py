"""Tool output failure detection via plugin registry."""

import json
from unittest.mock import MagicMock

import pytest
from common.tool_failure import (
    annotate_recoverable_tool_output,
    default_tool_output_indicates_failure,
    default_tool_output_is_recoverable,
    format_tool_invoke_exception,
    looks_like_apply_patch_reject,
    plain_text_tool_result_looks_like_error,
    tool_invoke_exception_is_infrastructure,
)
from workers.adapters.state_utils import tool_output_indicates_failure, tool_output_is_recoverable


def test_default_tool_output_indicates_failure_patterns():
    assert default_tool_output_indicates_failure("MCP error: connection refused") is True
    assert default_tool_output_indicates_failure("ok") is False
    assert default_tool_output_indicates_failure("log: Input validation error: x") is False


@pytest.mark.parametrize("error", ["Error: upstream 503, try again", "Error: permission denied"])
def test_errors_the_tool_reported_go_back_to_the_model_as_they_are(error):
    assert default_tool_output_is_recoverable(error) is True
    assert annotate_recoverable_tool_output(error) == error


def test_annotate_recoverable_tool_output_adds_old_text_hint():
    raw = "Error: old_text not found in /testbed/lib/matplotlib/__init__.py"
    annotated = annotate_recoverable_tool_output(raw)
    assert annotated.startswith(raw)
    assert "read_file_sandbox" in annotated
    assert "search_replace_sandbox" in annotated


def test_annotate_apply_patch_reject_json():
    raw = json.dumps(
        {"ok": False, "phase": "dry_run", "stdout": "patch does not apply", "stderr": ""}
    )
    assert looks_like_apply_patch_reject(raw) is True
    annotated = annotate_recoverable_tool_output(raw)
    assert "Fall back to search_replace_sandbox" in annotated


def test_annotate_leaves_unknown_errors_alone():
    raw = "MCP error: connection refused"
    assert annotate_recoverable_tool_output(raw) == raw


def test_plain_text_tool_result_looks_like_error_github_mcp_style():
    assert (
        plain_text_tool_result_looks_like_error(
            "failed to list issues: Could not resolve to a Repository"
        )
        is True
    )


def test_plain_text_tool_result_looks_like_error_ignores_json_payload():
    assert plain_text_tool_result_looks_like_error('{"status": "failed to locate server"}') is False


def test_plain_text_tool_result_looks_like_error_informational_prose():
    assert (
        plain_text_tool_result_looks_like_error("could not find matching entries in database")
        is True
    )


def test_state_utils_uses_runtime_registry_registration(mocker):
    """Mutating the registry changes state_utils evaluation (not a static default)."""

    class _StubTools:
        def tool_output_indicates_failure(self, output: str) -> bool:
            return output == "registry-stub-trigger"

        def tool_output_is_recoverable(self, output: str) -> bool:
            return output == "registry-stub-recoverable"

    stub_registry = MagicMock()
    stub_registry.tools = _StubTools()
    mocker.patch("common.plugins.registry.get_registry", return_value=stub_registry)

    assert tool_output_indicates_failure("registry-stub-trigger") is True
    assert tool_output_indicates_failure("anything-else") is False
    assert tool_output_is_recoverable("registry-stub-recoverable") is True
    assert tool_output_is_recoverable("registry-stub-trigger") is False


@pytest.mark.parametrize(
    "error",
    [
        "Error: ValidationError: 1 validation error for read_file_sandbox\npath\n  field required",
        "Error: ValidationError: 2 validation errors for read_file_sandbox\npath\n  field required",
        "Error: Input validation error: 'id' is required",
    ],
)
def test_rejected_arguments_get_a_hint(error):
    assert "fix arguments before retrying" in annotate_recoverable_tool_output(error)


def test_directory_errors_are_recoverable_with_hints():
    raw = "Error: IsADirectoryError: /tmp/foo"
    assert default_tool_output_is_recoverable(raw) is True
    annotated = annotate_recoverable_tool_output(raw)
    assert "list_dir_sandbox" in annotated


def test_tool_invoke_exception_is_infrastructure():
    from mcp.shared.exceptions import MCPError

    assert tool_invoke_exception_is_infrastructure(ConnectionError("refused")) is True
    assert (
        tool_invoke_exception_is_infrastructure(MCPError(code=-1, message="Connection closed"))
        is True
    )
    assert tool_invoke_exception_is_infrastructure(IsADirectoryError("/testbed/docs")) is False
    assert tool_invoke_exception_is_infrastructure(FileNotFoundError("/missing")) is False


def test_tool_invoke_exception_group_any_infra_leaf():
    group = ExceptionGroup(
        "task group",
        (IsADirectoryError("/testbed/docs"), ConnectionResetError("reset")),
    )
    assert tool_invoke_exception_is_infrastructure(group) is True


def test_format_tool_invoke_exception_uses_error_prefix():
    assert format_tool_invoke_exception(ValueError("bad arg")).startswith("Error: ValueError:")
