"""One-line summaries of a step failure for the CLI."""

from __future__ import annotations

from typing import Any

from common.error_codes import ErrorCode


def _append_preview(brief: str, preview: Any, *, preview_len: int) -> str:
    if not preview:
        return brief
    return f"{brief} ({str(preview)[:preview_len]})"


def _brief_from_last_assistant_content(
    code: str,
    error_details: dict[str, Any],
    *,
    preview_len: int,
) -> str | None:
    if code != ErrorCode.NO_SUBMIT_CALL:
        return None
    content = error_details.get("last_assistant_content")
    if not content:
        return None
    return _append_preview(code, content, preview_len=preview_len)


def _brief_from_tool_errors(
    code: str, error_details: dict[str, Any], *, preview_len: int
) -> str | None:
    tool_errors = error_details.get("last_tool_errors")
    if not isinstance(tool_errors, list) or not tool_errors:
        return None
    first = tool_errors[0] if isinstance(tool_errors[0], dict) else {}
    preview = first.get("preview") or first.get("tool")
    if not preview:
        return None
    return _append_preview(code, preview, preview_len=preview_len)


def _brief_from_message_keys(code: str, error_details: dict[str, Any], *, preview_len: int) -> str:
    for key in ("message", "error"):
        text = error_details.get(key)
        if text is not None and str(text) != code:
            return _append_preview(code, text, preview_len=preview_len)
    return code


def _brief_from_source_failures(
    code: str, error_details: dict[str, Any], *, preview_len: int
) -> str | None:
    if code != ErrorCode.MCP_UNAVAILABLE:
        return None
    failures = error_details.get("source_failures")
    if not isinstance(failures, list) or not failures:
        return None
    first = failures[0] if isinstance(failures[0], dict) else {}
    detail = first.get("error")
    if not detail:
        return None
    return _append_preview(code, detail, preview_len=preview_len)


def format_step_error_brief(
    error_code: str | None,
    error_details: dict[str, Any] | None,
    *,
    preview_len: int = 60,
) -> str:
    """One-line failure summary for CLI list --errors and show step."""
    if not error_code:
        return ""
    if not error_details:
        return error_code
    from_assistant = _brief_from_last_assistant_content(
        error_code, error_details, preview_len=preview_len
    )
    if from_assistant is not None:
        return from_assistant
    from_tools = _brief_from_tool_errors(error_code, error_details, preview_len=preview_len)
    if from_tools is not None:
        return from_tools
    from_sources = _brief_from_source_failures(error_code, error_details, preview_len=preview_len)
    if from_sources is not None:
        return from_sources
    for preview_key in ("tool_result_preview", "response_preview"):
        preview = error_details.get(preview_key)
        if preview:
            return _append_preview(
                error_code,
                preview,
                preview_len=preview_len,
            )
    return _brief_from_message_keys(error_code, error_details, preview_len=preview_len)


__all__ = ["format_step_error_brief"]
