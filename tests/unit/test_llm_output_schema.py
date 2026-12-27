"""Fitting output schemas to provider structured output."""

import pytest
from workers.llm.output_schema import closed_schema, drop_absent_nulls

NESTED = {
    "type": "object",
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "minItems": 1,
            "description": "Findings",
            "items": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "pattern": "^[a-z]+$"},
                    "level": {"type": "string", "enum": ["low", "high"]},
                    "note": {"type": ["string", "null"], "default": None},
                },
            },
        }
    },
}


def test_objects_are_closed_at_every_level_and_limits_become_hints():
    closed = closed_schema(NESTED, require_all=False)
    assert closed is not None
    items = closed["properties"]["items"]
    assert closed["additionalProperties"] is False
    assert items["description"] == "Findings (minItems: 1)"
    assert items["items"]["additionalProperties"] is False
    assert items["items"]["required"] == ["id"]
    assert items["items"]["properties"]["id"] == {
        "type": "string",
        "description": '(pattern: "^[a-z]+$")',
    }
    assert items["items"]["properties"]["note"] == {"type": ["string", "null"]}


def test_require_all_makes_optional_properties_nullable():
    closed = closed_schema(NESTED, require_all=True)
    assert closed is not None
    item = closed["properties"]["items"]["items"]
    assert item["required"] == ["id", "level", "note"]
    assert item["properties"]["id"]["type"] == "string"
    assert item["properties"]["level"] == {
        "type": ["string", "null"],
        "enum": ["low", "high", None],
    }


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object"},
        {"type": "string"},
        {"type": "object", "properties": {"a": {}}},
        {"type": "object", "properties": {"a": {"type": "object"}}},
        {"type": "object", "properties": {"a": {"type": "array"}}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": True},
        {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["b"]},
        {"type": "object", "properties": {"a": {"anyOf": [{"type": "string"}]}}},
        {"type": "object", "properties": {"a": {"type": "string"}}, "minProperties": 1},
    ],
)
def test_schemas_a_grammar_cannot_express_are_declined(schema):
    assert closed_schema(schema, require_all=False) is None


def test_the_authors_schema_is_not_modified():
    before = repr(NESTED)
    closed_schema(NESTED, require_all=True)
    assert repr(NESTED) == before


def test_drop_absent_nulls_only_removes_stand_ins():
    payload = {"items": [{"id": None, "level": None, "note": None, "extra": None}]}
    assert drop_absent_nulls(payload, NESTED) == {
        "items": [{"id": None, "note": None, "extra": None}]
    }
