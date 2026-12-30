"""Request and response shapes of the OpenAI Responses API (Azure opt-in)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from common.llm import ChatMessage, ChatResponse, TokenUsage, ToolDefinition
from workers.llm.base import joined_text, parsed_tool_call, token_usage
from workers.llm.openai import JSON_SCHEMA_NAME, function_arguments
from workers.llm.tool_schema import provider_parameters

if TYPE_CHECKING:
    from collections.abc import Sequence

    from openai.types.responses import Response


def input_items(messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": msg.tool_call_id or "",
                    "output": msg.content,
                }
            )
            continue
        if msg.content or not msg.tool_calls:
            role = "user" if msg.role == "human" else msg.role
            items.append({"type": "message", "role": role, "content": msg.content})
        items.extend(
            {
                "type": "function_call",
                "call_id": call.id,
                "name": call.name,
                "arguments": function_arguments(call),
            }
            for call in msg.tool_calls or []
        )
    return items


def function_tool(tool: ToolDefinition) -> dict[str, Any]:
    return {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
        "parameters": provider_parameters(tool),
        # This API defaults to strict, which rejects most MCP tool schemas.
        "strict": False,
    }


def json_text_format(schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "format": {
            "type": "json_schema",
            "name": JSON_SCHEMA_NAME,
            "schema": schema,
            "strict": True,
        }
    }


def _finish(response: Response, *, refused: bool) -> Literal["complete", "truncated", "refused"]:
    reason = response.incomplete_details.reason if response.incomplete_details else None
    if refused or reason == "content_filter":
        return "refused"
    return "truncated" if response.status == "incomplete" else "complete"


def _usage(response: Response) -> TokenUsage:
    usage = response.usage
    if usage is None:
        return token_usage(model_id=response.model, prompt=0, completion=0)
    input_details = usage.input_tokens_details
    output_details = usage.output_tokens_details
    return token_usage(
        model_id=response.model,
        prompt=usage.input_tokens,
        completion=usage.output_tokens,
        total=usage.total_tokens,
        cache_read_tokens=input_details and input_details.cached_tokens,
        cache_write_tokens=getattr(input_details, "cache_write_tokens", None),
        reasoning_tokens=output_details and output_details.reasoning_tokens,
    )


def _text_and_refusals(response: Response) -> tuple[list[str], list[str]]:
    parts = [part for item in response.output if item.type == "message" for part in item.content]
    texts = [part.text for part in parts if part.type == "output_text"]
    return texts, [part.refusal for part in parts if part.type == "refusal"]


def chat_response(response: Response) -> ChatResponse:
    if response.status == "failed":
        detail = response.error.message if response.error else "no detail given"
        raise RuntimeError(f"the model response failed: {detail}")
    texts, refusals = _text_and_refusals(response)
    return ChatResponse(
        content=joined_text(texts or refusals),
        tool_calls=[
            parsed_tool_call(name=item.name, arguments=item.arguments, call_id=item.call_id)
            for item in response.output
            if item.type == "function_call"
        ],
        usage=_usage(response),
        finish=_finish(response, refused=bool(refusals)),
    )
