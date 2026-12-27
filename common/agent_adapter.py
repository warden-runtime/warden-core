"""
Port and DTOs for agent adapters. No LangChain or MCP imports.

An adapter runs reason steps only. Commit and compensation steps call one tool with no
agent involved, so the worker makes those calls itself (``workers.tool_steps``).

Adapter contract (any run_step implementation must satisfy):
- Tools: reach MCP only through ``workers.gateway.ToolGateway``. It enforces the allowlist,
  ``tools.bind``, tool schemas, and hooks; an MCP session opened elsewhere is ungoverned.
- Final output: ``{ \"data\": <business dict>, \"facts\": <dict>? }``, with ``facts`` when
  tool-facts extractors are configured.
  Reason-step reasoning audit
  is recorded via ``AdapterHooks.after_reason_step`` at the adapter boundary, not on ``StepResult``.
- output_schema: validates the **inner** business object (the ``data`` value), enforced by the
  adapter and again in the engine on ingest.
- Tool failures: if any tool execution indicates failure (e.g. via return content or exception),
  fail the step with ExecutionStepError so the worker reports STEP_FAILED.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from common.resource_specs import ResourceSpec

AgentAdapterMode = Literal["react", "simple"]


class StepResult(BaseModel):
    """Result of run_step: envelope with ``data`` and optional tool-derived ``facts``."""

    output: dict[str, Any] = Field(default_factory=dict)

    model_config = {"extra": "forbid"}


class CompensationResult(BaseModel):
    """Result of a compensation step."""

    output: dict[str, Any] = Field(default_factory=dict)

    model_config = {"extra": "forbid"}


class ExecutionStepError(Exception):
    """A step failed for a known reason; ``error_details`` is reported to the engine."""

    def __init__(
        self, message: str, tool: str | None = None, error_details: dict[str, Any] | None = None
    ):
        super().__init__(message)
        self.tool = tool
        self.error_details = error_details or {"error": message, "tool": tool or "unknown"}


class AgentAdapterPort(ABC):
    """
    Port for agent adapters: run a reason step (LLM + tools) to a structured result.
    """

    @abstractmethod
    async def run_step(
        self,
        *,
        system_prompt: str,
        prompt_template: str,
        arguments: dict[str, Any],
        tool_specs: list[dict[str, Any]],
        resource_specs: list[ResourceSpec] | None = None,
        skill_specs: list[dict[str, Any]] | None = None,
        context: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
        max_turns: int | None = None,
        max_step_tokens: int | None = None,
        max_completion_tokens: int | None = None,
        facts_extractors: list[dict[str, Any]] | None = None,
        agent_adapter: AgentAdapterMode = "react",
        tool_bind_keys: list[str] | None = None,
    ) -> StepResult:
        """Run agentic loop: LLM with tools, execute tool calls through the gateway, repeat until done.

        Implements the adapter contract: allowlist on every tool name in state, final output
        via submit tool or fallback, output_schema validation when set, tool failure detection.

        Args:
            system_prompt: System prompt for the model.
            prompt_template: User prompt template (e.g. Jinja); filled with arguments.
            arguments: Resolved arguments for the template.
            tool_specs: List of tool dicts (name, optional output_schema); used as allowlist.
            resource_specs: Optional list of resource dicts (uri, optional metadata).
            context: Optional extra context (e.g. headers).
            output_schema: Optional step-level JSON Schema for final output; adapter validates payload when set.
            max_turns: Max LLM invocations for the ReAct loop; defaults to saga step YAML value.
            max_step_tokens: Optional accumulated provider total_tokens budget; None means unlimited.
            max_completion_tokens: Optional per-call generation cap (provider max_tokens); None means
                no Warden override.
            agent_adapter: ``react`` for ReAct + _submit; ``simple`` for single structured turn.
            tool_bind_keys: Reason/react ``tools.bind`` keys; saga values pin onto matching MCP args.

        Returns:

        Raises:
            ExecutionStepError: When a tool call fails or the gateway refuses it (e.g. tool not in allowlist).
        """
        ...
