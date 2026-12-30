"""Turn a reason step's answer into its result, whichever agent produced it."""

import logging
from typing import Any, Protocol

from common.agent_adapter import ExecutionStepError, StepResult
from common.error_details import build_step_error_details
from common.governance import admit_and_validate
from common.llm import ChatMessage
from common.plugins.context import db_conn_from_injection, execution_scope_from_injection
from common.plugins.registry import get_registry
from common.schemas.worker import WorkerBlueprint
from common.step_facts import StepFactsExtractionError, extract_step_facts
from common.step_output import wrap_step_output_data

logger = logging.getLogger(__name__)

OUTPUT_SCHEMA_VALIDATION_FAILED = "OUTPUT_SCHEMA_VALIDATION_FAILED"


class PayloadValidator(Protocol):
    def __call__(
        self, payload: dict[str, Any] | None, *, output_schema: dict[str, Any] | None
    ) -> dict[str, Any]: ...


def admit_step_output(
    payload: dict[str, Any], output_schema: dict[str, Any] | None, *, label: str
) -> dict[str, Any]:
    """Check an answer against the step's schema, repairing what is unambiguous."""
    if not output_schema:
        return payload
    try:
        return admit_and_validate(payload, output_schema, label)
    except Exception as exc:
        logger.warning("Step output schema validation failed: %s", exc)
        message = str(exc)
        raise ExecutionStepError(
            message,
            error_details=build_step_error_details(
                code=OUTPUT_SCHEMA_VALIDATION_FAILED,
                message=message,
                error=message,
                validation="output_schema",
            ),
        ) from exc


def validate_structured_payload(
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
    return admit_step_output(payload, output_schema, label="step output (structured)")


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


async def finalize_reason_step(
    *,
    worker_definition: WorkerBlueprint,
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
    validate_payload: PayloadValidator,
) -> StepResult:
    """Validate a reason step's answer, attach facts, and hand the transcript to audit hooks."""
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
            worker_definition=worker_definition,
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
