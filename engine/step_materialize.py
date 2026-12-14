"""Create SagaStepInstance rows from executable step specs (start + loop mint)."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from common.catalog_artifacts import parse_artifact_id
from common.loops import forward_idempotency_key, parse_executable_step
from common.models import SagaInstance, SagaStepInstance, StepStatus
from common.plugins.registry import get_registry
from common.schemas.failure import DEFAULT_ON_FAILURE_STRATEGY
from common.schemas.saga import (
    DEFAULT_MAX_TURNS,
    ENGINE_NATIVE_WORKER,
    ENGINE_NATIVE_WORKER_VERSION,
    CommitSagaStep,
    JoinSagasStep,
    ReasonSagaStep,
    ResourcesSpec,
    SkillsSpec,
    SpawnSagasStep,
    ToolsSpec,
)

if TYPE_CHECKING:
    from tortoise.backends.base.client import BaseDBAsyncClient


def _frozen_dict_asset(step_model: Any, clean: dict[str, Any], field: str) -> dict[str, Any] | None:
    embedded = getattr(step_model, field, None)
    if isinstance(embedded, dict):
        return embedded
    raw = clean.get(field)
    return raw if isinstance(raw, dict) else None


def _pin_id(step_model: Any, clean: dict[str, Any], field: str) -> Any:
    pinned = parse_artifact_id(getattr(step_model, field, None))
    if pinned is not None:
        return pinned
    return parse_artifact_id(clean.get(field))


def _skill_pin_ids(step_model: Any, clean: dict[str, Any]) -> list[str] | None:
    raw = getattr(step_model, "skills_artifact_ids", None)
    if not isinstance(raw, list):
        raw = clean.get("skills_artifact_ids")
    if not isinstance(raw, list):
        return None
    pins: list[str] = []
    for item in raw:
        parsed = parse_artifact_id(item)
        if parsed is None:
            continue
        pins.append(str(parsed))
    return pins


def _reason_fields(
    step_model: ReasonSagaStep | Any,
    *,
    prompt_artifact_id: Any = None,
    skills_artifact_ids: list[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(step_model, ReasonSagaStep):
        return {
            "max_step_tokens": None,
            "max_completion_tokens": None,
            "agent_adapter": "react",
            "prompt_ref": None,
            "prompt_artifact_id": None,
            "facts_extractors": [],
            "skills_artifact_ids": None,
        }
    return {
        "max_step_tokens": step_model.max_step_tokens,
        "max_completion_tokens": step_model.max_completion_tokens,
        "agent_adapter": step_model.agent_adapter,
        "prompt_ref": step_model.prompt,
        "prompt_artifact_id": prompt_artifact_id,
        "facts_extractors": (
            [f.model_dump() for f in step_model.facts] if step_model.facts else []
        ),
        "skills_artifact_ids": skills_artifact_ids,
    }


def _step_create_fields(
    *,
    saga: SagaInstance,
    step_spec: dict[str, Any],
    forward_seq: int,
    order_index: int,
) -> dict[str, Any]:
    clean = {k: v for k, v in step_spec.items() if not str(k).startswith("_")}
    loop_id = step_spec.get("_loop_id")
    iteration = step_spec.get("_loop_iteration")
    step_model = parse_executable_step(clean)
    loop_id_str = str(loop_id) if loop_id else None
    iteration_int = int(iteration) if iteration is not None else None
    compensation_definition = _frozen_dict_asset(step_model, clean, "compensation_definition")
    pin = getattr(step_model, "compensation", None)
    pin_name = None
    pin_version = None
    if pin is not None:
        pin_name = getattr(pin, "use", None)
        pin_version = getattr(pin, "version", None)
    if not pin_name and isinstance(compensation_definition, dict):
        raw_name = compensation_definition.get("step_definition_name")
        raw_version = compensation_definition.get("step_definition_version")
        pin_name = raw_name if isinstance(raw_name, str) and raw_name.strip() else pin_name
        pin_version = (
            raw_version if isinstance(raw_version, str) and raw_version.strip() else pin_version
        )
    output_schema_ref = getattr(step_model, "output_schema", None)
    if not isinstance(output_schema_ref, str) or not output_schema_ref.strip():
        raw_ref = clean.get("output_schema")
        output_schema_ref = raw_ref if isinstance(raw_ref, str) and raw_ref.strip() else None
    output_schema_artifact_id = _pin_id(step_model, clean, "output_schema_artifact_id")
    skills_artifact_ids = _skill_pin_ids(step_model, clean)
    prompt_artifact_id = _pin_id(step_model, clean, "prompt_artifact_id")
    base = {
        "span_id": uuid.uuid4().hex[:16],
        "saga_trace_id": saga.trace_id,
        "namespace": saga.namespace,
        "saga": saga,
        "step_id": step_model.id,
        "step_name": step_model.name,
        "order_index": order_index,
        "forward_seq": forward_seq,
        "loop_id": loop_id_str,
        "iteration": iteration_int,
        "idempotency_key": forward_idempotency_key(
            trace_id=saga.trace_id,
            step_id=step_model.id,
            loop_id=loop_id_str,
            iteration=iteration_int,
        ),
        "timeout_seconds": step_model.timeout_seconds,
        "status": StepStatus.PENDING,
        "step_kind": step_model.kind,
        "resolved_arguments": {},
        "output_payload": None,
        "error_details": None,
        "compensation_definition": compensation_definition,
        "compensation_definition_name": pin_name,
        "compensation_definition_version": pin_version,
        "output_schema_ref": output_schema_ref,
        "output_schema_artifact_id": output_schema_artifact_id,
        "hitl_retry_count": 0,
        "pending_review_payload": None,
        "when_cel": step_model.when.cel if step_model.when else None,
        "on_failure_strategy": DEFAULT_ON_FAILURE_STRATEGY,
    }
    if isinstance(step_model, (SpawnSagasStep, JoinSagasStep)):
        base.update(
            {
                "max_turns": DEFAULT_MAX_TURNS,
                "worker": ENGINE_NATIVE_WORKER,
                "worker_version": ENGINE_NATIVE_WORKER_VERSION,
                "tools_allow": [],
                "tools_bind": [],
                "resources_allow": [],
                "skills_allow": [],
                "parameters_spec": {},
                "policy_name": None,
                "policy_artifact_id": None,
                "hitl_required": False,
                "hitl_max_retries": None,
                "hitl_retry_guidance": None,
                "step_definition_name": None,
                "step_definition_version": None,
                "input_ports": {},
            }
        )
        base.update(_reason_fields(None))
        return base

    if not isinstance(step_model, (ReasonSagaStep, CommitSagaStep)):
        raise ValueError(f"Unsupported step kind for materialization: {step_model.kind!r}")

    base["step_definition_name"] = step_model.step_definition_name
    base["step_definition_version"] = step_model.step_definition_version
    base["input_ports"] = dict(step_model.inputs or {})
    if step_model.on_failure is not None:
        base["on_failure_strategy"] = step_model.on_failure.strategy
    else:
        base["on_failure_strategy"] = DEFAULT_ON_FAILURE_STRATEGY

    tools_spec = step_model.tools or ToolsSpec()
    resources_spec = step_model.resources or ResourcesSpec()
    skills_spec = (
        step_model.skills
        if isinstance(step_model, ReasonSagaStep) and step_model.skills is not None
        else SkillsSpec()
    )
    policy_artifact_id = _pin_id(step_model, clean, "policy_artifact_id")
    base.update(
        {
            "max_turns": step_model.max_turns,
            "worker": step_model.worker,
            "worker_version": step_model.worker_version,
            "tools_allow": [t.model_dump(mode="json") for t in tools_spec.allow],
            "tools_bind": list(tools_spec.bind),
            "resources_allow": [r.model_dump(mode="json") for r in resources_spec.allow],
            "skills_allow": [s.model_dump(mode="json") for s in skills_spec.allow],
            "parameters_spec": clean.get("with") or {},
            "policy_name": step_model.policy,
            "policy_artifact_id": policy_artifact_id,
            "hitl_required": step_model.hitl,
            "hitl_max_retries": step_model.hitl_max_retries if step_model.hitl else None,
            "hitl_retry_guidance": step_model.hitl_retry_guidance if step_model.hitl else None,
        }
    )
    base.update(
        _reason_fields(
            step_model,
            prompt_artifact_id=prompt_artifact_id,
            skills_artifact_ids=skills_artifact_ids,
        )
    )
    return base


async def materialize_executable_steps(
    *,
    saga: SagaInstance,
    step_specs: list[dict[str, Any]],
    start_forward_seq: int,
    start_order_index: int,
    conn: BaseDBAsyncClient,
) -> list[SagaStepInstance]:
    """Persist forward step rows for ``step_specs`` with contiguous forward_seq.

    ``step_specs`` may include ``_loop_id`` / ``_loop_iteration`` annotations from
    loop materialization helpers. Compensation, policy, and output-schema pins must
    already be on each frozen step dict (start hydrate copies catalog deploy pins).

    All rows are written in one bulk INSERT (not one per step); ``on_step_created`` then
    fires per step, in ``forward_seq`` order, once every row exists.
    """
    steps = [
        SagaStepInstance(
            **_step_create_fields(
                saga=saga,
                step_spec=step_spec,
                forward_seq=start_forward_seq + offset,
                order_index=start_order_index + offset,
            )
        )
        for offset, step_spec in enumerate(step_specs)
    ]
    if steps:
        await SagaStepInstance.bulk_create(steps, using_db=conn)
        for step in steps:
            # ``bulk_create`` leaves instances marked unsaved; mark them as ``create`` would, so
            # a later full ``save()`` (no update_fields) is an UPDATE, not a second INSERT.
            step._saved_in_db = True
    for step in steps:
        await get_registry().engine.on_step_created(saga=saga, step=step, conn=conn)
    return steps
