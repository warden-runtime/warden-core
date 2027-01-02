"""Pydantic schemas for engine API request/response bodies."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class HealthResponse(BaseModel):
    """Response for GET /v1/health."""

    status: str = Field(default="ok", description="Liveness: API process is up")


class ReadinessResponse(BaseModel):
    """Response for GET /v1/health/ready."""

    status: Literal["ready"]
    database: Literal["ok"]


class StartSagaRequest(BaseModel):
    """Request body for POST /v1/sagas/start."""

    namespace: str = Field(default="default", description="Saga definition namespace")
    name: str = Field(..., description="Saga definition name")
    version: str = Field(..., description="Saga definition version")
    input: dict[str, Any] = Field(default_factory=dict, description="Initial saga context input")
    idempotency_key: str | None = Field(
        default=None,
        description=(
            "Client idempotency key scoped to namespace, name, and version; when set, "
            "returns the existing saga trace_id if one was already started with this key "
            "for the same definition. Reusing the key for a different definition returns 409."
        ),
    )


class StartSagaResponse(BaseModel):
    """Response body for POST /v1/sagas/start (202 Accepted)."""

    trace_id: str = Field(..., description="Created saga instance trace_id (32-char hex)")
    created: bool = Field(
        ...,
        description="True when a new saga instance was created; false on idempotent replay.",
    )


class HumanDecisionResponse(BaseModel):
    """Response for HITL decision enqueue (202 Accepted)."""

    status: Literal["queued", "already_queued", "requeued"]
    idempotency_key: str


class HumanRetryResponse(BaseModel):
    """Response for HITL step retry enqueue (202 Accepted)."""

    status: Literal["queued", "already_queued", "requeued"]
    idempotency_key: str
    retry_token: str | None = None


class RecoveryResponse(BaseModel):
    """Response for operator recovery enqueue (202 Accepted)."""

    status: Literal["ok", "scheduled", "claim_active", "requeued", "failed"]
    idempotency_key: str | None = None
    worker_command_key: str | None = None
    recovery_token: str | None = None


class ManifestDeployResponse(BaseModel):
    """Response body for POST /v1/manifests (200 OK)."""

    message: str = Field(..., description="Success message from registry")
    dry_run: bool = Field(
        default=False,
        description="True when the request used dry_run=true (validated, not persisted).",
    )


class HumanRetryRequest(BaseModel):
    """Optional body for manual HITL retry."""

    retry_token: str | None = Field(
        default=None,
        min_length=8,
        max_length=128,
        description=(
            "Optional idempotency token for this HTTP request; "
            "omit to generate a new token on each call."
        ),
    )
    guidance: str | None = Field(
        default=None,
        max_length=4096,
        description=(
            "Operator note for this retry run, passed to the worker as _hitl_retry.guidance "
            "(overrides the step manifest hitl_retry_guidance for this attempt)."
        ),
    )


class OperatorRecoveryRequest(BaseModel):
    """Body for operator retry-step / retry-compensation."""

    recovery_token: str | None = Field(
        default=None,
        min_length=8,
        max_length=128,
        description=(
            "Optional client-supplied token (8–128 chars). When provided, duplicate recovery "
            "requests with the same token and parameters return the original 202 response "
            "without re-enqueueing work."
        ),
    )
    force: bool = Field(
        default=False,
        description="Release a non-stale worker claim (reason steps; commit requires allow_destructive).",
    )
    allow_destructive: bool = Field(
        default=False,
        description="Required with force on commit steps (duplicate side-effect risk).",
    )
    reason: str | None = Field(
        default=None,
        max_length=4096,
        description="Optional operator note for audit hooks.",
    )


class StartCompensationRequest(OperatorRecoveryRequest):
    """Body for operator start-compensation."""

    skip_undo: bool = Field(
        default=False,
        description=(
            "Do not undo this step: you have taken care of it yourself. The rollback goes on "
            "with the steps before it."
        ),
    )
    approve_undo: bool = Field(
        default=False,
        description=(
            "Send the undo of this step that its policy or hitl held back. Cannot be combined "
            "with skip_undo."
        ),
    )

    @model_validator(mode="after")
    def one_choice_per_undo(self) -> "StartCompensationRequest":
        if self.skip_undo and self.approve_undo:
            raise ValueError("skip_undo and approve_undo exclude each other")
        return self


class HumanDecisionRequest(BaseModel):
    """Body for a HITL decision."""

    decision: Literal["APPROVE", "REJECT"] = Field(
        ...,
        description="Human decision for this step.",
    )
    output: dict[str, Any] | None = Field(
        default=None,
        description="Optional output override when approving a reason step.",
    )
    error_details: dict[str, Any] | None = Field(
        default=None,
        description="Optional structured rejection reason.",
    )


class SagaDefinitionItem(BaseModel):
    """One row in GET /v1/definitions/sagas."""

    id: str = Field(..., description="Saga definition UUID")
    namespace: str
    name: str
    version: str
    is_active: bool
    created_at: datetime
    updated_at: datetime
    body: dict[str, Any] | None = Field(
        default=None,
        description="Full manifest blueprint when include_body=true on by-id GET.",
    )


class SagaDefinitionListResponse(BaseModel):
    """Response for GET /v1/definitions/sagas."""

    items: list[SagaDefinitionItem]
    limit: int
    offset: int
    has_more: bool = Field(..., description="True when len(items) == limit (more pages may exist).")
    total: int | None = Field(
        default=None,
        description="Total matching rows when include_total=true was requested.",
    )


class DefinitionActiveUpdate(BaseModel):
    """PATCH body to soft-enable or soft-disable a catalog definition."""

    is_active: bool


class WorkerDefinitionItem(BaseModel):
    """One row in GET /v1/definitions/workers."""

    id: str = Field(..., description="Worker definition UUID")
    namespace: str
    name: str
    version: str
    is_active: bool
    created_at: datetime
    updated_at: datetime
    body: dict[str, Any] | None = Field(
        default=None,
        description="Full manifest body when include_body=true on by-id GET.",
    )


class WorkerDefinitionListResponse(BaseModel):
    """Response for GET /v1/definitions/workers."""

    items: list[WorkerDefinitionItem]
    limit: int
    offset: int
    has_more: bool = Field(..., description="True when len(items) == limit (more pages may exist).")
    total: int | None = Field(
        default=None,
        description="Total matching rows when include_total=true was requested.",
    )


class StepDefinitionItem(BaseModel):
    """One row in GET /v1/definitions/steps."""

    id: str = Field(..., description="Step definition UUID")
    namespace: str
    name: str
    version: str
    is_active: bool
    created_at: datetime
    updated_at: datetime
    body: dict[str, Any] | None = Field(
        default=None,
        description="Full step manifest blueprint when include_body=true on by-id GET.",
    )


class StepDefinitionListResponse(BaseModel):
    """Response for GET /v1/definitions/steps."""

    items: list[StepDefinitionItem]
    limit: int
    offset: int
    has_more: bool = Field(..., description="True when len(items) == limit (more pages may exist).")
    total: int | None = Field(
        default=None,
        description="Total matching rows when include_total=true was requested.",
    )


class SagaInstanceItem(BaseModel):
    """One row in GET /v1/sagas (instance list)."""

    trace_id: str
    namespace: str
    definition_id: str
    definition_name: str | None = None
    definition_version: str | None = None
    status: str
    started_at: datetime
    start_idempotency_key: str | None = None
    parent_trace_id: str | None = None


class SagaInstanceListResponse(BaseModel):
    """Response for GET /v1/sagas."""

    items: list[SagaInstanceItem]
    limit: int
    offset: int
    has_more: bool = Field(..., description="True when len(items) == limit (more pages may exist).")
    total: int | None = Field(
        default=None,
        description="Total matching rows when include_total=true was requested.",
    )


class SagaStepInstanceItem(BaseModel):
    """One row in GET /v1/sagas/{trace_id}/steps."""

    step_span_id: str
    saga_trace_id: str
    namespace: str
    step_id: str
    step_name: str
    step_kind: str
    order_index: int
    forward_seq: int = 0
    loop_id: str | None = None
    iteration: int | None = None
    status: str
    worker: str
    worker_version: str
    started_at: datetime
    end_time: datetime | None = None
    compensates_span_id: str | None = None
    error_code: str | None = Field(
        default=None,
        description="Why the step failed. Always set when status is FAILED.",
    )
    error_details: dict[str, Any] | None = Field(
        default=None,
        description="Message and context that go with error_code.",
    )
    call_sent_at: datetime | None = Field(
        default=None,
        description="When the step last sent a tool call; null if it never did.",
    )
    timing: dict[str, Any] | None = Field(
        default=None,
        description="Merged worker/engine execution timing buckets (milliseconds).",
    )
    usage: dict[str, Any] | None = Field(
        default=None,
        description="Worker LLM token usage (provider-reported); sibling of timing.",
    )


class SagaStepInstanceListResponse(BaseModel):
    """Response for GET /v1/sagas/{trace_id}/steps."""

    items: list[SagaStepInstanceItem]
    limit: int
    offset: int
    has_more: bool = Field(..., description="True when len(items) == limit (more pages may exist).")
    total: int | None = Field(
        default=None,
        description="Total matching rows when include_total=true was requested.",
    )


class SagaStepInstanceDetail(SagaStepInstanceItem):
    """One saga step instance with execution payloads (GET .../steps/{step_span_id})."""

    resolved_arguments: dict[str, Any] | None = Field(
        default=None,
        description="Evaluated step inputs after JSONPath resolution.",
    )
    output_payload: dict[str, Any] | None = Field(
        default=None,
        description="Worker output on complete/fail; business data often under output.data.",
    )
    prompt_ref: str | None = Field(
        default=None,
        description="Prompt template filename for reason steps.",
    )


class PendingReviewStepItem(BaseModel):
    """One HITL-held step awaiting human approval/rejection."""

    namespace: str
    saga_trace_id: str
    step_span_id: str
    step_id: str
    step_name: str
    step_kind: Literal["reason", "commit", "spawn_sagas", "join_sagas"]
    order_index: int
    worker: str
    worker_version: str
    review_subject: str
    review_payload: dict[str, Any]
    started_at: datetime


class PendingReviewStepListResponse(BaseModel):
    """Response for GET /v1/sagas/pending-review."""

    items: list[PendingReviewStepItem]
    limit: int
    offset: int
    has_more: bool = Field(..., description="True when len(items) == limit (more pages may exist).")
    total: int | None = Field(
        default=None,
        description="Total matching rows when include_total=true was requested.",
    )
