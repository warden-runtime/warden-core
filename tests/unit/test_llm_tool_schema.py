"""Provider tool payloads keep the tool's schema."""

from common.llm import ToolDefinition
from workers.llm.tool_schema import anthropic_tool, openai_tool


def test_payloads_keep_descriptions_enums_and_nested_types():
    properties = {
        "mode": {"type": "string", "enum": ["a", "b"], "description": "How."},
        "rows": {"type": "array", "items": {"type": "object", "properties": {"n": {}}}},
    }
    tool = ToolDefinition(
        name="t",
        description="d",
        input_schema={"type": "object", "properties": properties, "required": ["mode"]},
    )
    schema = openai_tool(tool)["function"]["parameters"]
    assert schema == {"type": "object", "properties": properties, "required": ["mode"]}
    assert anthropic_tool(tool) == {"name": "t", "description": "d", "input_schema": schema}


def test_provider_limits_are_worked_around():
    tool = ToolDefinition(
        name="t",
        input_schema={
            "anyOf": [{"required": ["default"]}],
            "properties": {"default": {"type": ["array", "null"], "default": {"type": "array"}}},
        },
    )
    assert openai_tool(tool)["function"]["parameters"] == {
        "type": "object",
        "properties": {
            "default": {"type": ["array", "null"], "default": {"type": "array"}, "items": {}}
        },
    }
