"""Agent adapter for an agent that runs as its own service.

Implements ``design/external-agent-contract.md``: one HTTP request per attempt, answered
with the step's output. The agent reaches tools only through the attempt's MCP address.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal

import httpx2
from common.agent_adapter import (
    AgentAdapterMode,
    AgentAdapterPort,
    ExecutionStepError,
    StepResult,
)
from common.error_details import build_step_error_details
from common.execution_timing import WorkerTimingAccumulator
from common.llm import ChatMessage
from common.plugins.context import execution_scope_from_injection
from common.tool_arg_bind import bound_arguments_from_step
from opentelemetry.propagate import inject
from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from workers.adapters.reason_result import finalize_reason_step, validate_structured_payload
from workers.gateway import ToolGateway
from workers.gateway.server import AgentAttempt, agent_gateway
from workers.utils import resolve_step_prompt

if TYPE_CHECKING:
    from common.resource_specs import ResourceSpec
    from common.schemas.worker import ExternalAgentConfig, WorkerBlueprint

logger = logging.getLogger(__name__)

CONTRACT_VERSION = "2026-12"
AGENT_ERROR = "AGENT_ERROR"
AGENT_FAILED = "AGENT_FAILED"

_MAX_ATTEMPTS = 3
_RETRY_DELAYS_S = (1.0, 4.0)
_CONNECT_TIMEOUT_S = 10.0
_MAX_REPLY_BYTES = 4 * 1024 * 1024
_PREVIEW_CHARS = 500


class _Completed(BaseModel):
    status: Literal["completed"]
    output: dict[str, Any]


class _AgentError(BaseModel):
    code: str
    message: str


class _Failed(BaseModel):
    status: Literal["failed"]
    error: _AgentError


_REPLY: TypeAdapter[_Completed | _Failed] = TypeAdapter(
    Annotated[_Completed | _Failed, Field(discriminator="status")]
)


@dataclass(frozen=True)
class _Outcome:
    """What one attempt produced: an output, or why there is none."""

    output: dict[str, Any] | None = None
    error: ExecutionStepError | None = None
    retryable: bool = False


def _agent_error(message: str, *, retryable: bool, **extra: Any) -> _Outcome:
    error = ExecutionStepError(
        message, error_details=build_step_error_details(code=AGENT_ERROR, message=message, **extra)
    )
    return _Outcome(error=error, retryable=retryable)


def _read_reply(status: int, body: bytes) -> _Outcome:
    preview = body[:_PREVIEW_CHARS].decode(errors="replace")
    if status != 200:
        return _agent_error(
            f"Agent answered HTTP {status}",
            retryable=status in (408, 429) or status >= 500,
            http_status=status,
            response_preview=preview,
        )
    try:
        reply = _REPLY.validate_json(body)
    except ValidationError as exc:
        problem = exc.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(part) for part in problem["loc"])
        return _agent_error(
            f"Agent reply does not follow the contract: {where or 'body'}: {problem['msg']}",
            retryable=True,
            response_preview=preview,
        )
    if isinstance(reply, _Completed):
        return _Outcome(output=reply.output)
    message = f"Agent reported a failure: {reply.error.code}: {reply.error.message}"
    return _Outcome(
        error=ExecutionStepError(
            message,
            error_details=build_step_error_details(
                code=AGENT_FAILED, message=message, agent_code=reply.error.code
            ),
        )
    )


def _request_headers(agent: ExternalAgentConfig) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if agent.auth_env is not None:
        token = os.environ.get(agent.auth_env, "").strip()
        if not token:
            message = f"agent.auth_env names {agent.auth_env}, which is not set on the worker"
            raise ExecutionStepError(
                message,
                error_details=build_step_error_details(code="AGENT_AUTH_MISSING", message=message),
            )
        headers["Authorization"] = f"Bearer {token}"
    inject(headers)
    return headers


async def _send(client: httpx2.AsyncClient, url: str, body: dict[str, Any]) -> _Outcome:
    """Make one attempt. Failures are returned, so the caller can decide about retrying."""
    try:
        async with client.stream("POST", url, content=json.dumps(body)) as response:
            received = bytearray()
            async for chunk in response.aiter_bytes():
                received += chunk
                if len(received) > _MAX_REPLY_BYTES:
                    return _agent_error(
                        f"Agent reply is larger than {_MAX_REPLY_BYTES} bytes", retryable=False
                    )
            return _read_reply(response.status_code, bytes(received))
    except httpx2.RequestError as exc:
        return _agent_error(
            f"No reply from the agent: {type(exc).__name__}: {exc}".rstrip(": "), retryable=True
        )


class ExternalAgentAdapter(AgentAdapterPort):
    """Sends reason steps to the worker manifest's ``agent.url``."""

    def __init__(
        self,
        worker_definition: WorkerBlueprint,
        agent: ExternalAgentConfig,
        context: dict[str, Any] | None = None,
    ) -> None:
        self._worker_definition = worker_definition
        self._agent = agent
        self._context = context or {}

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
        """Run the step on the agent.

        Turn and token limits are ignored: Warden cannot see the agent's model calls, and
        deploy rejects steps that set them.
        """
        del max_turns, max_step_tokens, max_completion_tokens, agent_adapter
        ctx = context or self._context
        # Connecting to tools uses up the step's time too.
        deadline = asyncio.get_running_loop().time() + float(ctx["timeout_seconds"])
        headers = _request_headers(self._agent)
        async with ToolGateway.open(
            worker_definition=self._worker_definition,
            tool_specs=tool_specs or [],
            resource_specs=resource_specs or None,
            skill_specs=skill_specs or None,
            bound_arguments=bound_arguments_from_step(arguments, tool_bind_keys),
            context=ctx,
        ) as gateway:
            tool_names = [tool.name for tool in gateway.tools]
            template_context: dict[str, Any] = {**arguments, "allowed_tools": tool_names}
            if gateway.skills:
                template_context["allowed_skills"] = gateway.skills
            prompt = resolve_step_prompt(
                prompt_template=prompt_template, template_context=template_context
            )
            task = {
                "instructions": system_prompt,
                "prompt": prompt,
                "input": arguments,
                "output_schema": output_schema,
            }
            attempt, output = await self._run_attempts(
                gateway, headers=headers, task=task, ctx=ctx, deadline=deadline
            )

        return await finalize_reason_step(
            worker_definition=self._worker_definition,
            ctx=ctx,
            system_prompt=system_prompt,
            prompt_template=prompt_template,
            final_input=prompt,
            allowed_tool_names=tool_names,
            transcript=_transcript(system_prompt, prompt, attempt, output),
            raw_payload=output,
            output_schema=output_schema,
            tool_results=attempt.tool_results,
            facts_extractors=facts_extractors,
            validate_payload=validate_structured_payload,
        )

    async def _run_attempts(
        self,
        gateway: ToolGateway,
        *,
        headers: dict[str, str],
        task: dict[str, Any],
        ctx: dict[str, Any],
        deadline: float,
    ) -> tuple[AgentAttempt, dict[str, Any]]:
        """Return the attempt that completed; retry only while no tool call went through."""
        clock = asyncio.get_running_loop().time
        timing = ctx.get("timing")
        # No read timeout: the worker cancels the step when its time runs out.
        timeout = httpx2.Timeout(None, connect=_CONNECT_TIMEOUT_S)
        async with httpx2.AsyncClient(headers=headers, timeout=timeout) as client:
            number = 0
            while True:
                number += 1
                async with agent_gateway.attempt(
                    gateway,
                    timing=timing if isinstance(timing, WorkerTimingAccumulator) else None,
                ) as attempt:
                    body = _request_body(
                        attempt, task=task, ctx=ctx, timeout_seconds=deadline - clock()
                    )
                    outcome = await _send(client, self._agent.url, body)
                if outcome.error is None:
                    return attempt, outcome.output or {}
                delay = _retry_delay(number, outcome, attempt)
                if delay is None or clock() + delay >= deadline:
                    outcome.error.error_details["attempts"] = number
                    raise outcome.error
                logger.warning("Agent attempt %d failed, retrying: %s", number, outcome.error)
                await asyncio.sleep(delay)


def _retry_delay(number: int, outcome: _Outcome, attempt: AgentAttempt) -> float | None:
    """Seconds to wait before another attempt, or None when there must not be one."""
    if not outcome.retryable or attempt.tool_call_forwarded or number >= _MAX_ATTEMPTS:
        return None
    return _RETRY_DELAYS_S[number - 1]


def _request_body(
    attempt: AgentAttempt, *, task: dict[str, Any], ctx: dict[str, Any], timeout_seconds: float
) -> dict[str, Any]:
    scope = execution_scope_from_injection(ctx)
    return {
        "contract": CONTRACT_VERSION,
        "attempt_id": attempt.id,
        "step": {
            "id": ctx.get("step_id"),
            "namespace": scope.namespace if scope else None,
            "saga_trace_id": scope.trace_id if scope else None,
            "step_span_id": scope.step_span_id if scope else None,
        },
        "timeout_seconds": round(timeout_seconds, 1),
        "task": task,
        "tools": {"url": attempt.url, "token": attempt.token},
        "model": None,
    }


def _transcript(
    system_prompt: str, prompt: Any, attempt: AgentAttempt, output: dict[str, Any]
) -> list[ChatMessage]:
    """What Warden saw of the run: the task, governed tool calls, and the answer."""
    return [
        ChatMessage(role="system", content=system_prompt),
        ChatMessage(
            role="human", content=prompt if isinstance(prompt, str) else json.dumps(prompt)
        ),
        *attempt.transcript,
        ChatMessage(role="assistant", content=json.dumps(output, ensure_ascii=False)),
    ]
