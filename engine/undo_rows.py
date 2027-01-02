"""Undo rows that the engine settles itself, without a worker command."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from common.models import SagaInstance, SagaStepInstance, StepStatus

if TYPE_CHECKING:
    from tortoise.backends.base.client import BaseDBAsyncClient


# Keys in a forward step's ``error_details`` that say why its undo was not sent. The rollback
# waits at AWAITING_RECOVERY until an operator settles the step.
UNDO_VALUES_MISSING = "undo_values_missing"
UNDO_NEEDS_APPROVAL = "undo_needs_approval"


async def create_engine_undo_row(
    saga: SagaInstance,
    forward: SagaStepInstance,
    *,
    status: StepStatus,
    idempotency_key: str,
    output: dict[str, Any] | None,
    db_conn: BaseDBAsyncClient,
) -> SagaStepInstance:
    """Record where the undo of ``forward`` stands.

    ``COMPENSATING``: the LIFO walk is parked on a spawn until its children are terminal (the
    walk treats it like an in-flight worker undo; ``maybe_resume_spawn_compensation`` resumes
    it). ``COMPENSATED``: there was nothing left to wait for. ``SKIPPED``: an operator took
    care of it, so the walk passes it over.
    """
    return await SagaStepInstance.create(
        span_id=uuid.uuid4().hex[:16],
        compensates_span_id=forward.span_id,
        saga_trace_id=saga.trace_id,
        namespace=forward.namespace,
        saga=saga,
        step_id=forward.step_id,
        step_name=forward.step_name,
        order_index=forward.order_index,
        forward_seq=forward.forward_seq,
        loop_id=forward.loop_id,
        iteration=forward.iteration,
        idempotency_key=idempotency_key,
        timeout_seconds=forward.timeout_seconds,
        max_turns=forward.max_turns,
        status=status,
        worker=forward.worker,
        worker_version=forward.worker_version,
        step_kind=forward.step_kind,
        tools_allow=[],
        resources_allow=[],
        parameters_spec={},
        resolved_arguments={},
        prompt_ref=None,
        output_payload=output,
        compensation_definition=None,
        output_schema_ref=None,
        output_schema_artifact_id=None,
        policy_name=None,
        pending_review_payload=None,
        using_db=db_conn,
    )
