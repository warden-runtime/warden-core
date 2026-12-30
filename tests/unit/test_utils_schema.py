"""Unit tests for common.utils schema helpers."""

import pytest
from common.utils import assert_output_schema_bind_supported


def test_assert_output_schema_bind_supported_allows_github_triage_shape() -> None:
    assert_output_schema_bind_supported(
        {
            "type": "object",
            "required": ["summary", "recommended_issue_number", "comment_body"],
            "properties": {
                "summary": {"type": "string", "minLength": 1},
                "recommended_issue_number": {"type": ["integer", "null"], "minimum": 1},
                "comment_body": {"type": ["string", "null"], "minLength": 1},
            },
            "additionalProperties": False,
        }
    )


@pytest.mark.parametrize(
    "keyword",
    ["if", "then", "else", "allOf", "anyOf", "oneOf", "$ref", "$defs", "definitions"],
)
def test_assert_output_schema_bind_supported_rejects_composition(keyword: str) -> None:
    schema = {
        "type": "object",
        "properties": {
            "event": {
                "type": "object",
                "properties": {"op": {"type": "string"}},
                keyword: [{"type": "object"}] if keyword != "$ref" else "#/definitions/x",
            }
        },
    }
    with pytest.raises(ValueError, match="unsupported keyword"):
        assert_output_schema_bind_supported(schema)
