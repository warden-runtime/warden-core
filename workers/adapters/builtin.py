"""
Agent adapter: ChatModelPort and the native ReAct loop (_submit for reason steps).
"""

import json
import logging
from types import SimpleNamespace
from typing import Any

from common.agent_adapter import (
    AgentAdapterMode,
    AgentAdapterPort,
    ExecutionStepError,
    StepResult,
)
from common.error_details import build_step_error_details
from common.execution_timing import WorkerTimingAccumulator
from common.execution_usage import WorkerUsageAccumulator
from common.llm import ChatMessage, ChatModelPort, ToolDefinition
from common.models import ProviderSecret
from common.resource_specs import ResourceSpec
from common.schemas.saga import DEFAULT_MAX_TURNS
from common.schemas.worker import WorkerBlueprint
from common.tool_arg_bind import bound_arguments_from_step
from workers.adapters.react_loop import (
    ReactLoopResult,
    run_react_loop,
)
from workers.adapters.reason_result import (
    OUTPUT_SCHEMA_VALIDATION_FAILED,
    admit_step_output,
    finalize_reason_step,
    validate_structured_payload,
)
from workers.adapters.simple_schema import resolve_effective_schema
from workers.gateway import ToolGateway
from workers.gateway.gateway import SUBMIT_TOOL_NAME
from workers.llm import build_llm
from workers.llm.structured import invoke_structured_output, schema_retry_max_attempts
from workers.utils import resolve_step_prompt

logger = logging.getLogger(__name__)


def _timing_acc_from_context(context: dict[str, Any] | None) -> WorkerTimingAccumulator | None:
    if not context:
        return None
    raw = context.get("timing")
    return raw if isinstance(raw, WorkerTimingAccumulator) else None


def _usage_acc_from_context(context: dict[str, Any] | None) -> WorkerUsageAccumulator | None:
    if not context:
        return None
    raw = context.get("usage")
    return raw if isinstance(raw, WorkerUsageAccumulator) else None


def _react_log_preview_len(context: dict[str, Any]) -> int | None:
    """Optional per-command transcript verbosity from injection context."""
    raw = context.get("react_log_preview_len")
    if raw is None:
        return None
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return None


def _human_message_content(final_input: Any) -> str:
    """Content for the human ChatMessage from a resolved step prompt.

    String prompts (Jinja / inline templates) are passed through as plain text.
    Structured dict/list inputs stay JSON so models still receive a parseable object.
    """
    if isinstance(final_input, str):
        return final_input
    return json.dumps(final_input, default=str)


def _initial_messages(system_prompt: str, final_input: Any) -> list[ChatMessage]:
    return [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(role="human", content=_human_message_content(final_input)),
    ]


_GENERIC_SUBMIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "result": {"type": "object", "description": "Final structured result for the step."}
    },
}


def _submit_tool(output_schema: dict[str, Any] | None = None) -> ToolDefinition:
    """The virtual ``_submit`` tool; the ReAct loop handles the call itself.

    When ``output_schema`` is set the model sees that schema directly, instead of a generic
    ``result`` object. Post-submit ``admit_step_output`` remains the hard gate.
    """
    typed = bool(output_schema and output_schema.get("properties"))
    shape = (
        "matching the step output schema (required fields and types)"
        if typed
        else "(e.g. summary and any required keys)"
    )
    return ToolDefinition(
        name=SUBMIT_TOOL_NAME,
        description=(
            f"Call exactly once when the task is complete with the final structured result {shape}. "
            "Must be the only tool call in that turn — never batch with other tools."
        ),
        input_schema=output_schema if typed and output_schema else _GENERIC_SUBMIT_SCHEMA,
    )


def _validate_submit_payload(
    payload: dict[str, Any] | None,
    *,
    output_schema: dict[str, Any] | None,
) -> dict[str, Any]:
    if payload is None:
        raise ExecutionStepError(
            "Agent did not call _submit with a result. Step output must be submitted via _submit.",
            error_details={"error": "no_submit_call"},
        )
    if payload == {}:
        raise ExecutionStepError(
            "Agent called _submit with empty result. Step output must include the required structure (e.g. summary, events).",
            error_details={"error": "empty_submit_result"},
        )
    return admit_step_output(payload, output_schema, label="step output (_submit)")


def _is_output_schema_validation_error(exc: ExecutionStepError) -> bool:
    return exc.error_details.get("code") == OUTPUT_SCHEMA_VALIDATION_FAILED


def _reject_simple_settings(
    *,
    tool_bind_keys: list[str] | None,
    skill_specs: list[dict[str, Any]],
    tool_specs: list[dict[str, Any]],
    resource_specs: list[ResourceSpec],
) -> None:
    """``simple`` is one model call, so it has nothing to do with tools."""
    if tool_bind_keys:
        code, message = "agent_adapter_invalid", "simple agent-adapter does not support tools.bind"
    elif skill_specs:
        code, message = "SKILL_INVALID", "simple agent-adapter does not support skills.allow"
    elif tool_specs or resource_specs:
        code = "simple_adapter_tool_conflict"
        message = "simple agent-adapter cannot run with MCP tools or resources"
    else:
        return
    raise ExecutionStepError(
        message, error_details=build_step_error_details(code=code, message=message)
    )


def _last_submit_tool_call_id(transcript: list[ChatMessage]) -> str | None:
    for msg in reversed(transcript):
        if msg.role != "assistant" or not msg.tool_calls:
            continue
        for tool_call in msg.tool_calls:
            if tool_call.name == SUBMIT_TOOL_NAME:
                return tool_call.id or None
    return None


def _count_assistant_turns(transcript: list[ChatMessage]) -> int:
    return sum(1 for msg in transcript if msg.role == "assistant")


def _append_submit_schema_feedback(
    transcript: list[ChatMessage],
    *,
    error: ExecutionStepError,
    output_schema: dict[str, Any] | None,
) -> list[ChatMessage]:
    tool_call_id = _last_submit_tool_call_id(transcript) or ""
    payload = {
        "ok": False,
        "error": "output_schema_validation_failed",
        "message": str(error),
        "schema": output_schema,
    }
    return [
        *transcript,
        ChatMessage(
            role="tool",
            name=SUBMIT_TOOL_NAME,
            tool_call_id=tool_call_id,
            content=json.dumps(payload, ensure_ascii=False),
        ),
    ]


class BuiltinAdapter(AgentAdapterPort):
    """
    Agent adapter using ToolGateway and ChatModelPort. MCP sessions are short-lived
    per step; do not hold connections across commands.
    """

    def __init__(
        self,
        worker_definition: WorkerBlueprint,
        secret: ProviderSecret | SimpleNamespace,
        context: dict[str, Any] | None = None,
    ) -> None:
        self._worker_definition = worker_definition
        self._secret = secret
        self._context = context or {}

    def _build_llm(self, max_tokens: int | None) -> ChatModelPort:
        worker = self._worker_definition
        return build_llm(
            provider=worker.provider or "",
            model_name=worker.model_name or "",
            temperature=worker.temperature,
            api_key=self._secret.api_key,
            max_tokens=max_tokens,
        )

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
        ctx = context or self._context
        if agent_adapter == "simple":
            _reject_simple_settings(
                tool_bind_keys=tool_bind_keys,
                skill_specs=skill_specs or [],
                tool_specs=tool_specs or [],
                resource_specs=resource_specs or [],
            )
            return await self._run_simple_step(
                system_prompt=system_prompt,
                prompt_template=prompt_template,
                arguments=arguments,
                output_schema=output_schema,
                ctx=ctx,
                max_step_tokens=max_step_tokens,
                max_completion_tokens=max_completion_tokens,
            )

        return await self._run_react_step(
            system_prompt=system_prompt,
            prompt_template=prompt_template,
            arguments=arguments,
            tool_specs=tool_specs or [],
            resource_specs=resource_specs,
            skill_specs=skill_specs,
            ctx=ctx,
            output_schema=output_schema,
            max_turns=max_turns if max_turns is not None else DEFAULT_MAX_TURNS,
            max_step_tokens=max_step_tokens,
            max_completion_tokens=max_completion_tokens,
            facts_extractors=facts_extractors,
            tool_bind_keys=tool_bind_keys,
        )

    async def _run_react_step(
        self,
        *,
        system_prompt: str,
        prompt_template: str,
        arguments: dict[str, Any],
        tool_specs: list[dict[str, Any]],
        resource_specs: list[ResourceSpec] | None,
        skill_specs: list[dict[str, Any]] | None,
        ctx: dict[str, Any],
        output_schema: dict[str, Any] | None,
        max_turns: int,
        max_step_tokens: int | None,
        max_completion_tokens: int | None,
        facts_extractors: list[dict[str, Any]] | None,
        tool_bind_keys: list[str] | None,
    ) -> StepResult:
        timing_acc = _timing_acc_from_context(ctx)
        if timing_acc is not None:
            timing_acc.start("adapter_setup")
        async with ToolGateway.open(
            worker_definition=self._worker_definition,
            tool_specs=tool_specs,
            resource_specs=resource_specs or None,
            skill_specs=skill_specs or None,
            bound_arguments=bound_arguments_from_step(arguments, tool_bind_keys),
            context=ctx,
        ) as gateway:
            allowed_tool_names = [tool.name for tool in gateway.tools]
            template_context: dict[str, Any] = {
                **arguments,
                "allowed_tools": [*allowed_tool_names, SUBMIT_TOOL_NAME],
            }
            if gateway.skills:
                template_context["allowed_skills"] = gateway.skills
            final_input = resolve_step_prompt(
                prompt_template=prompt_template,
                template_context=template_context,
            )
            logger.info("Resolved prompt template: %s", final_input)

            llm = self._build_llm(max_completion_tokens)
            llm_with_tools = llm.bind_tools([*gateway.tools, _submit_tool(output_schema)])
            if timing_acc is not None:
                timing_acc.stop("adapter_setup", bucket="setup_ms")

            loop_result = await self._run_loop_until_valid(
                llm=llm_with_tools,
                messages=_initial_messages(system_prompt, final_input),
                gateway=gateway,
                output_schema=output_schema,
                turn_budget=max_turns,
                max_step_tokens=max_step_tokens,
                ctx=ctx,
            )
            return await finalize_reason_step(
                worker_definition=self._worker_definition,
                ctx=ctx,
                system_prompt=system_prompt,
                prompt_template=prompt_template,
                final_input=final_input,
                allowed_tool_names=allowed_tool_names,
                transcript=loop_result.transcript,
                raw_payload=loop_result.submit_payload,
                output_schema=output_schema,
                tool_results=loop_result.tool_results,
                facts_extractors=facts_extractors,
                validate_payload=_validate_submit_payload,
            )

    async def _run_loop_until_valid(
        self,
        *,
        llm: ChatModelPort,
        messages: list[ChatMessage],
        gateway: ToolGateway,
        output_schema: dict[str, Any] | None,
        turn_budget: int,
        max_step_tokens: int | None,
        ctx: dict[str, Any],
    ) -> ReactLoopResult:
        """Run the loop; on an answer that misses the schema, tell the model and resume.

        The last answer is returned even if it is invalid: finalizing reports that.
        """
        remaining_turns = turn_budget
        attempts_left = schema_retry_max_attempts()
        tool_results: list[dict[str, Any]] | None = None
        while True:
            attempts_left -= 1
            try:
                result = await run_react_loop(
                    llm=llm,
                    initial_messages=messages,
                    gateway=gateway,
                    max_turns=remaining_turns,
                    log_preview_len=_react_log_preview_len(ctx),
                    timing_acc=_timing_acc_from_context(ctx),
                    usage_acc=_usage_acc_from_context(ctx),
                    max_step_tokens=max_step_tokens,
                    earlier_tool_results=tool_results,
                )
            except ExecutionStepError:
                raise
            except Exception as e:
                logger.exception("ReAct loop failed: %s", e)
                raise ExecutionStepError(
                    str(e),
                    error_details={"error": str(e), "phase": "agent_invoke"},
                ) from e
            try:
                _validate_submit_payload(result.submit_payload, output_schema=output_schema)
                return result
            except ExecutionStepError as exc:
                if attempts_left <= 0 or not _is_output_schema_validation_error(exc):
                    return result
                logger.info(
                    "ReAct _submit schema validation failed; resuming (%d attempt(s) left)",
                    attempts_left,
                )
                messages = _append_submit_schema_feedback(
                    result.transcript, error=exc, output_schema=output_schema
                )
            tool_results = result.tool_results
            remaining_turns = max(1, turn_budget - _count_assistant_turns(result.transcript))

    async def _run_simple_step(
        self,
        *,
        system_prompt: str,
        prompt_template: str,
        arguments: dict[str, Any],
        output_schema: dict[str, Any] | None,
        ctx: dict[str, Any],
        max_step_tokens: int | None,
        max_completion_tokens: int | None,
    ) -> StepResult:
        timing_acc = _timing_acc_from_context(ctx)
        final_input = resolve_step_prompt(
            prompt_template=prompt_template, template_context={**arguments}
        )
        logger.info("Resolved prompt template: %s", final_input)
        schema = resolve_effective_schema(output_schema)
        if timing_acc is not None:
            timing_acc.start("adapter_setup")
        llm = self._build_llm(max_completion_tokens)
        messages = _initial_messages(system_prompt, final_input)
        if timing_acc is not None:
            timing_acc.stop("adapter_setup", bucket="setup_ms")
        try:
            validated = await invoke_structured_output(
                llm,
                messages,
                schema,
                timing_acc=timing_acc,
                usage_acc=_usage_acc_from_context(ctx),
                max_step_tokens=max_step_tokens,
            )
        except ExecutionStepError:
            raise
        except Exception as e:
            logger.exception("Structured simple step failed: %s", e)
            raise ExecutionStepError(
                str(e),
                error_details={"error": str(e), "phase": "structured_invoke"},
            ) from e

        answer = ChatMessage(role="assistant", content=json.dumps(validated, ensure_ascii=False))
        return await finalize_reason_step(
            worker_definition=self._worker_definition,
            ctx=ctx,
            system_prompt=system_prompt,
            prompt_template=prompt_template,
            final_input=final_input,
            allowed_tool_names=[],
            transcript=[*messages, answer],
            raw_payload=validated,
            output_schema=output_schema,
            tool_results=None,
            facts_extractors=None,
            validate_payload=validate_structured_payload,
        )
