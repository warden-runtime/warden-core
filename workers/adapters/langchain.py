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
from common.config import get_settings
from common.error_details import build_step_error_details
from common.execution_timing import WorkerTimingAccumulator
from common.execution_usage import WorkerUsageAccumulator
from common.governance import admit_and_validate
from common.llm import ChatMessage, ToolDefinition
from common.models import ProviderSecret
from common.plugins.context import db_conn_from_injection, execution_scope_from_injection
from common.plugins.registry import get_registry
from common.resource_specs import ResourceSpec
from common.schemas.saga import DEFAULT_MAX_TURNS
from common.schemas.worker import WorkerBlueprint
from common.step_facts import StepFactsExtractionError, extract_step_facts
from common.step_output import wrap_step_output_data
from common.tool_arg_bind import bound_arguments_from_step
from workers.adapters.react_loop import (
    ReactLoopResult,
    run_react_loop,
)
from workers.adapters.simple_schema import resolve_effective_schema
from workers.gateway import ToolGateway
from workers.gateway.gateway import SUBMIT_TOOL_NAME
from workers.llm import build_llm
from workers.llm.structured import invoke_structured_output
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


_GENERIC_SUBMIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "result": {"type": "object", "description": "Final structured result for the step."}
    },
}


def _submit_tool(output_schema: dict[str, Any] | None = None) -> ToolDefinition:
    """The virtual ``_submit`` tool; the ReAct loop handles the call itself.

    When ``output_schema`` is set the model sees that schema directly, instead of a generic
    ``result`` object. Post-submit ``admit_and_validate`` remains the hard gate.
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
    if output_schema:
        try:
            return admit_and_validate(payload, output_schema, "step output (_submit)")
        except Exception as e:
            logger.warning("Step output schema validation failed: %s", e)
            message = str(e)
            raise ExecutionStepError(
                message,
                error_details=build_step_error_details(
                    code="OUTPUT_SCHEMA_VALIDATION_FAILED",
                    message=message,
                    error=message,
                    validation="output_schema",
                ),
            ) from e
    return payload


def _is_output_schema_validation_error(exc: ExecutionStepError) -> bool:
    details = exc.error_details or {}
    return (
        details.get("code") == "OUTPUT_SCHEMA_VALIDATION_FAILED"
        or details.get("validation") == "output_schema"
    )


def _schema_retry_max_attempts() -> int:
    settings = get_settings()
    if not settings.llm_schema_retry_enabled:
        return 1
    return settings.llm_schema_retry_max_attempts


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


def _validate_structured_payload(
    payload: dict[str, Any] | None,
    *,
    output_schema: dict[str, Any] | None,
) -> dict[str, Any]:
    if payload is None or payload == {}:
        message = "Structured step output must be a non-empty JSON object."
        raise ExecutionStepError(
            message,
            error_details=build_step_error_details(
                code="empty_structured_result",
                message=message,
                error="empty_structured_result",
            ),
        )
    if output_schema:
        try:
            return admit_and_validate(payload, output_schema, "step output (structured)")
        except Exception as e:
            logger.exception("Step output schema validation failed: %s", e)
            message = str(e)
            raise ExecutionStepError(
                message,
                error_details=build_step_error_details(
                    code="OUTPUT_SCHEMA_VALIDATION_FAILED",
                    message=message,
                    error=message,
                    validation="output_schema",
                ),
            ) from e
    return payload


def _reason_step_output_envelope(
    validated: dict[str, Any],
    *,
    tool_results: list[dict[str, Any]] | None,
    facts_extractors: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Wrap validated submit payload and attach tool-derived facts when configured."""
    envelope: dict[str, Any] = wrap_step_output_data(validated)
    if not facts_extractors:
        return envelope
    try:
        facts = extract_step_facts(tool_results, facts_extractors)
    except StepFactsExtractionError as exc:
        details = build_step_error_details(
            code=exc.code,
            message=exc.message,
            tool=exc.tool,
            field=exc.field,
        )
        if exc.tool_result_preview:
            details["tool_result_preview"] = exc.tool_result_preview
        if exc.truncation_limit is not None:
            details["truncation_limit"] = exc.truncation_limit
        raise ExecutionStepError(
            exc.message,
            tool=exc.tool,
            error_details=details,
        ) from exc
    if facts:
        envelope["facts"] = facts
    return envelope


class LangChainAdapter(AgentAdapterPort):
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

    async def _finalize_reason_step(
        self,
        *,
        ctx: dict[str, Any],
        system_prompt: str,
        prompt_template: str,
        final_input: Any,
        allowed_tool_names: list[str],
        transcript: list[ChatMessage],
        raw_payload: dict[str, Any] | None,
        output_schema: dict[str, Any] | None,
        tool_results: list[dict[str, Any]] | None,
        facts_extractors: list[dict[str, Any]] | None,
        validate_payload: Any,
    ) -> StepResult:
        scope = execution_scope_from_injection(ctx)
        conn = db_conn_from_injection(ctx)
        if scope is not None:
            await get_registry().tools.on_allowlist_passed(
                scope=scope,
                tool_names=allowed_tool_names,
                allowed_tool_names=allowed_tool_names,
                message_count=len(transcript),
                worker_definition=ctx.get("worker_definition"),
                conn=conn,
            )

        audit_payload = raw_payload if raw_payload is not None else {}
        step_error: ExecutionStepError | None = None
        output: dict[str, Any] | None = None
        try:
            validated = validate_payload(raw_payload, output_schema=output_schema)
            output = _reason_step_output_envelope(
                validated,
                tool_results=tool_results,
                facts_extractors=facts_extractors,
            )
            audit_payload = validated
        except ExecutionStepError as exc:
            step_error = exc

        if scope is not None:
            await get_registry().adapter.after_reason_step(
                messages=transcript,
                scope=scope,
                result=StepResult(output=output or {"data": audit_payload}),
                conn=conn,
                worker_definition=self._worker_definition,
                system_prompt=system_prompt,
                prompt_template=prompt_template,
                rendered_input=final_input,
                allowed_tool_names=allowed_tool_names,
                submit_payload=audit_payload,
                output_validation_failed=step_error is not None,
            )

        if step_error is not None:
            raise step_error
        return StepResult(output=output or {})

    async def _run_simple_step(
        self,
        *,
        system_prompt: str,
        prompt_template: str,
        final_input: Any,
        output_schema: dict[str, Any] | None,
        ctx: dict[str, Any],
        timing_acc: WorkerTimingAccumulator | None,
        usage_acc: WorkerUsageAccumulator | None,
        max_step_tokens: int | None,
        max_completion_tokens: int | None,
        tool_specs: list[dict[str, Any]],
        resource_specs: list[ResourceSpec],
    ) -> StepResult:
        if tool_specs or resource_specs:
            raise ExecutionStepError(
                "simple agent-adapter cannot run with MCP tools or resources",
                error_details={"code": "simple_adapter_tool_conflict"},
            )
        schema = resolve_effective_schema(output_schema)
        if timing_acc is not None:
            timing_acc.start("adapter_setup")
        llm = build_llm(
            provider=self._worker_definition.provider,
            model_name=self._worker_definition.model_name,
            temperature=float(self._worker_definition.temperature),
            api_key=self._secret.api_key,
            max_tokens=max_completion_tokens,
        )
        initial_messages = [
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="human", content=_human_message_content(final_input)),
        ]
        if timing_acc is not None:
            timing_acc.stop("adapter_setup", bucket="setup_ms")
        try:
            validated = await invoke_structured_output(
                llm,
                initial_messages,
                schema,
                timing_acc=timing_acc,
                usage_acc=usage_acc,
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

        transcript = initial_messages + [
            ChatMessage(role="assistant", content=json.dumps(validated, ensure_ascii=False)),
        ]
        return await self._finalize_reason_step(
            ctx=ctx,
            system_prompt=system_prompt,
            prompt_template=prompt_template,
            final_input=final_input,
            allowed_tool_names=[],
            transcript=transcript,
            raw_payload=validated,
            output_schema=output_schema,
            tool_results=None,
            facts_extractors=None,
            validate_payload=_validate_structured_payload,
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
        timing_acc = _timing_acc_from_context(ctx)
        usage_acc = _usage_acc_from_context(ctx)
        turn_budget = max_turns if max_turns is not None else DEFAULT_MAX_TURNS
        resources = resource_specs or []
        skills = skill_specs or []

        if agent_adapter == "simple":
            if tool_bind_keys:
                raise ExecutionStepError(
                    "simple agent-adapter does not support tools.bind",
                    error_details=build_step_error_details(
                        code="agent_adapter_invalid",
                        message="simple agent-adapter does not support tools.bind",
                    ),
                )
            if skills:
                raise ExecutionStepError(
                    "simple agent-adapter does not support skills.allow",
                    error_details=build_step_error_details(
                        code="SKILL_INVALID",
                        message="simple agent-adapter does not support skills.allow",
                    ),
                )
            template_context = {**arguments}
            final_input = resolve_step_prompt(
                prompt_template=prompt_template,
                template_context=template_context,
            )
            logger.info("Resolved prompt template: %s", final_input)
            return await self._run_simple_step(
                system_prompt=system_prompt,
                prompt_template=prompt_template,
                final_input=final_input,
                output_schema=output_schema,
                ctx=ctx,
                timing_acc=timing_acc,
                usage_acc=usage_acc,
                max_step_tokens=max_step_tokens,
                max_completion_tokens=max_completion_tokens,
                tool_specs=tool_specs or [],
                resource_specs=resources,
            )

        if timing_acc is not None:
            timing_acc.start("adapter_setup")
        async with ToolGateway.open(
            worker_definition=self._worker_definition,
            tool_specs=tool_specs or [],
            resource_specs=resources or None,
            skill_specs=skills or None,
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

            llm = build_llm(
                provider=self._worker_definition.provider,
                model_name=self._worker_definition.model_name,
                temperature=float(self._worker_definition.temperature),
                api_key=self._secret.api_key,
                max_tokens=max_completion_tokens,
            )
            llm_with_tools = llm.bind_tools([*gateway.tools, _submit_tool(output_schema)])
            loop_messages = [
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="human", content=_human_message_content(final_input)),
            ]
            if timing_acc is not None:
                timing_acc.stop("adapter_setup", bucket="setup_ms")

            max_schema_attempts = _schema_retry_max_attempts()
            remaining_turns = turn_budget
            loop_result: ReactLoopResult | None = None
            for schema_attempt in range(1, max_schema_attempts + 1):
                try:
                    loop_result = await run_react_loop(
                        llm=llm_with_tools,
                        initial_messages=loop_messages,
                        gateway=gateway,
                        max_turns=remaining_turns,
                        log_preview_len=_react_log_preview_len(ctx),
                        timing_acc=timing_acc,
                        usage_acc=usage_acc,
                        max_step_tokens=max_step_tokens,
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
                    _validate_submit_payload(
                        loop_result.submit_payload,
                        output_schema=output_schema,
                    )
                    break
                except ExecutionStepError as exc:
                    if (
                        not _is_output_schema_validation_error(exc)
                        or schema_attempt >= max_schema_attempts
                    ):
                        break
                    logger.info(
                        "ReAct _submit schema validation failed (attempt %s/%s); soft-retrying",
                        schema_attempt,
                        max_schema_attempts,
                    )
                    loop_messages = _append_submit_schema_feedback(
                        loop_result.transcript,
                        error=exc,
                        output_schema=output_schema,
                    )
                    used_turns = _count_assistant_turns(loop_result.transcript)
                    remaining_turns = max(1, turn_budget - used_turns)

            if loop_result is None:
                raise ExecutionStepError(
                    "ReAct schema soft-retry produced no result",
                    error_details={"code": "react_schema_retry_empty"},
                )

            return await self._finalize_reason_step(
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
