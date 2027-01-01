"""Unit tests for common.error_details helpers."""

from __future__ import annotations

from common.error_details import format_step_error_brief


def test_format_step_error_brief_without_details_or_code() -> None:
    assert format_step_error_brief("STEP_FAILED", None) == "STEP_FAILED"
    assert format_step_error_brief(None, {"message": "iteration failed"}) == ""


def test_format_step_error_brief_prefers_last_tool_errors() -> None:
    code = "NO_SUBMIT_CALL"
    details = {
        "message": "no submit",
        "last_tool_errors": [{"tool": "list_issues", "preview": "failed to list issues: bad repo"}],
    }
    brief = format_step_error_brief(code, details)
    assert brief.startswith("NO_SUBMIT_CALL (failed to list issues")


def test_format_step_error_brief_prefers_last_assistant_content_for_no_submit() -> None:
    code = "NO_SUBMIT_CALL"
    details = {
        "message": "no submit",
        "reason": "model_text_exit",
        "last_assistant_content": "I finished the work without calling _submit.",
    }
    brief = format_step_error_brief(code, details)
    assert brief.startswith("NO_SUBMIT_CALL (I finished the work")


def test_format_step_error_brief_simple_lane_STRUCTURED_OUTPUT_FAILED() -> None:
    code = "STRUCTURED_OUTPUT_FAILED"
    details = {
        "message": "Model did not return valid structured JSON for this step.",
    }
    brief = format_step_error_brief(code, details)
    assert "STRUCTURED_OUTPUT_FAILED" in brief
    assert "Model did not return" in brief


def test_format_step_error_brief_facts_tool_result_preview() -> None:
    code = "FACT_EXTRACTION_FAILED"
    details = {
        "message": "tool returned error",
        "tool_result_preview": "failed to list issues: no repo",
    }
    brief = format_step_error_brief(code, details)
    assert "FACT_EXTRACTION_FAILED" in brief
    assert "failed to list issues" in brief


def test_format_step_error_brief_WORKER_CONFIG_LOAD_FAILED() -> None:
    code = "WORKER_CONFIG_LOAD_FAILED"
    details = {
        "error": (
            "No API key found for openai (Namespace: default). "
            "Add a row to provider_secrets or set the provider's API key in the environment."
        ),
    }
    brief = format_step_error_brief(code, details)
    assert brief.startswith("WORKER_CONFIG_LOAD_FAILED (No API key found for openai")


def test_format_step_error_brief_tool_result_truncated() -> None:
    code = "TOOL_RESULT_TRUNCATED"
    details = {
        "message": "tool 'list_issues' result was truncated at the worker record limit",
        "tool_result_preview": '{"totalCount": 1, "issues": [{"body": "yy',
        "truncation_limit": 8000,
    }
    brief = format_step_error_brief(code, details)
    assert "TOOL_RESULT_TRUNCATED" in brief
    assert "totalCount" in brief


def test_format_step_error_brief_surfaces_mcp_source_failures() -> None:
    code = "MCP_UNAVAILABLE"
    details = {
        "source_failures": [
            {
                "name": "github",
                "error": (
                    "Required worker environment variable(s) not set or empty: "
                    "GITHUB_PERSONAL_ACCESS_TOKEN"
                ),
            }
        ],
    }
    brief = format_step_error_brief(code, details, preview_len=120)
    assert brief.startswith("MCP_UNAVAILABLE")
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" in brief
