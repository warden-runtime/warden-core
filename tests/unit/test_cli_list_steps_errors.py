"""Unit tests for warden list steps error surfacing."""

from __future__ import annotations

import pytest
from cli import app
from typer.testing import CliRunner

_runner = CliRunner()
_TRACE = "a" * 32


def _failed_step_items() -> dict:
    return {
        "items": [
            {
                "order_index": 0,
                "forward_seq": 0,
                "loop_id": None,
                "iteration": None,
                "step_id": "triage",
                "status": "FAILED",
                "step_kind": "reason",
                "step_span_id": "1" * 16,
                "worker": "github-triage",
                "compensates_span_id": None,
                "error_code": "NO_SUBMIT_CALL",
                "error_details": {
                    "message": "Agent did not call _submit",
                    "last_tool_errors": [
                        {"tool": "list_issues", "preview": "failed to list issues: bad repo"}
                    ],
                },
            }
        ]
    }


def test_list_steps_marks_failed_with_asterisk(monkeypatch):
    monkeypatch.setattr(
        "cli._fetch_engine_get_json",
        lambda path, *, params=None: _failed_step_items(),
    )
    result = _runner.invoke(app, ["list", "steps", "--trace-id", _TRACE])
    assert result.exit_code == 0
    assert "FAILED*" in result.stdout
    assert "--errors" in result.stdout
    assert "seq" in result.stdout
    assert "loop" in result.stdout


def test_list_steps_errors_prints_briefs(monkeypatch):
    monkeypatch.setattr(
        "cli._fetch_engine_get_json",
        lambda path, *, params=None: _failed_step_items(),
    )
    result = _runner.invoke(app, ["list", "steps", "--trace-id", _TRACE, "--errors"])
    assert result.exit_code == 0
    assert "triage (seq 0):" in result.stdout
    assert "NO_SUBMIT_CALL" in result.stdout
    assert "failed to list issues" in result.stdout


def test_list_steps_shows_loop_columns(monkeypatch):
    monkeypatch.setattr(
        "cli._fetch_engine_get_json",
        lambda path, *, params=None: {
            "items": [
                {
                    "order_index": 0,
                    "forward_seq": 0,
                    "loop_id": "refine",
                    "iteration": 1,
                    "step_id": "attempt",
                    "status": "COMPLETED",
                    "step_kind": "reason",
                    "step_span_id": "1" * 16,
                    "worker": "w",
                    "compensates_span_id": None,
                }
            ]
        },
    )
    result = _runner.invoke(app, ["list", "steps", "--trace-id", _TRACE])
    assert result.exit_code == 0
    assert "refine" in result.stdout
    assert "attempt" in result.stdout


def test_list_steps_errors_rejects_json():
    result = _runner.invoke(
        app,
        ["list", "steps", "--trace-id", _TRACE, "--errors", "--json"],
    )
    assert result.exit_code == 1
    assert "--errors" in result.stderr


def _held_rollback(*, settled: bool) -> dict:
    base = {"loop_id": None, "iteration": None, "step_kind": "reason", "worker": "w"}
    greet = {
        **base,
        "forward_seq": 0,
        "step_id": "greet",
        "status": "COMPLETED",
        "step_span_id": "1" * 16,
        "compensates_span_id": None,
        "error_details": {"undo_values_missing": {"id": "$.steps.greet.output.data.id"}},
    }
    undo = {
        **greet,
        "status": "SKIPPED",
        "step_span_id": "2" * 16,
        "compensates_span_id": "1" * 16,
        "error_details": None,
    }
    return {"items": [greet, undo] if settled else [greet]}


def test_list_steps_names_the_step_that_stopped_a_rollback(monkeypatch):
    monkeypatch.setattr(
        "cli._fetch_engine_get_json", lambda path, *, params=None: _held_rollback(settled=False)
    )
    listed = _runner.invoke(app, ["list", "steps", "--trace-id", _TRACE])
    assert "COMPLETED*" in listed.stdout
    assert "--errors" in listed.stdout
    errors = _runner.invoke(app, ["list", "steps", "--trace-id", _TRACE, "--errors"])
    assert "undo not sent, missing id ($.steps.greet.output.data.id)" in errors.stdout
    assert f"start-compensation {_TRACE} {'1' * 16} --skip-undo" in errors.stdout


def test_list_steps_drops_the_notice_once_the_undo_is_settled(monkeypatch):
    monkeypatch.setattr(
        "cli._fetch_engine_get_json", lambda path, *, params=None: _held_rollback(settled=True)
    )
    result = _runner.invoke(app, ["list", "steps", "--trace-id", _TRACE, "--errors"])
    assert result.exit_code == 0
    assert "COMPLETED*" not in result.stdout
    assert "undo not sent" not in result.stdout


def test_list_steps_errors_offers_both_ways_on_after_a_failed_undo(monkeypatch):
    items = _failed_step_items()
    items["items"][0] |= {"step_span_id": "2" * 16, "compensates_span_id": "1" * 16}
    monkeypatch.setattr("cli._fetch_engine_get_json", lambda path, *, params=None: items)
    result = _runner.invoke(app, ["list", "steps", "--trace-id", _TRACE, "--errors"])
    assert f"start-compensation {_TRACE} {'1' * 16} --skip-undo" in result.stdout
    assert f"retry-compensation {_TRACE} {'2' * 16}" in result.stdout


@pytest.mark.parametrize(
    ("hold", "text"),
    [
        ({"reason": "policy_denied", "policy": "limit.yaml"}, "policy limit.yaml does not allow"),
        (
            {"reason": "policy_error", "policy": "limit.yaml", "message": "no such key"},
            "policy limit.yaml could not be evaluated: no such key",
        ),
        ({"reason": "review"}, "it needs your review"),
    ],
)
def test_list_steps_shows_the_undo_that_waits_for_approval(monkeypatch, hold, text):
    items = _held_rollback(settled=False)
    items["items"][0]["error_details"] = {
        "undo_needs_approval": {**hold, "tool": "refund", "arguments": {"amount": 500}}
    }
    monkeypatch.setattr("cli._fetch_engine_get_json", lambda path, *, params=None: items)
    out = _runner.invoke(app, ["list", "steps", "--trace-id", _TRACE, "--errors"]).stdout
    assert f"undo not sent, {text}" in out
    assert 'refund {"amount": 500}' in out
    for flag in ("--approve-undo", "--skip-undo"):
        assert f"start-compensation {_TRACE} {'1' * 16} {flag}\n" in out
    items["items"][0]["namespace"] = "shop"
    out = _runner.invoke(app, ["list", "steps", "--trace-id", _TRACE, "--errors"]).stdout
    assert f"start-compensation {_TRACE} {'1' * 16} --approve-undo --namespace shop\n" in out


def test_start_compensation_takes_one_choice_only(monkeypatch):
    monkeypatch.setattr("cli._post_recovery", lambda *a, **k: pytest.fail("must not be sent"))
    command = ["saga", "start-compensation", _TRACE, "1" * 16, "--skip-undo", "--approve-undo"]
    assert _runner.invoke(app, command).exit_code == 2
