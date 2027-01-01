import uuid
from enum import StrEnum
from typing import Any

from tortoise import fields, models


class EventType(StrEnum):
    """Events that trigger the Engine state machine."""

    SAGA_STARTED = "SAGA_STARTED"
    STEP_COMPLETED = "STEP_COMPLETED"
    STEP_FAILED = "STEP_FAILED"
    STEP_COMPENSATED = "STEP_COMPENSATED"
    SAGA_COMPLETED = "SAGA_COMPLETED"
    SAGA_COMPENSATED = "SAGA_COMPENSATED"
    SAGA_FAILED = "SAGA_FAILED"
    COMPENSATION_FAILED = "COMPENSATION_FAILED"
    HUMAN_APPROVED = "HUMAN_APPROVED"
    HUMAN_REJECTED = "HUMAN_REJECTED"
    HUMAN_RETRY = "HUMAN_RETRY"


class StepStatus(StrEnum):
    """Where a step is in its lifecycle. Why it failed is ``SagaStepInstance.error_code``."""

    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    COMPENSATING = "COMPENSATING"
    COMPENSATED = "COMPENSATED"
    SKIPPED = "SKIPPED"
    AWAITING_HUMAN = "AWAITING_HUMAN"


class SagaStatus(StrEnum):
    """The high-level status of the entire saga."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_HUMAN = "AWAITING_HUMAN"
    AWAITING_RECOVERY = "AWAITING_RECOVERY"
    COMPENSATING = "COMPENSATING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    COMPENSATED = "COMPENSATED"


class SagaDefinition(models.Model):
    """
    Read-only template for creating SagaInstances.
    Managed by the Control Plane.
    """

    id = fields.UUIDField(primary_key=True, default=uuid.uuid4)
    namespace = fields.CharField(max_length=50, default="default", db_index=True)

    name = fields.CharField(max_length=128)
    version = fields.CharField(max_length=50, default="0.0.1")
    is_active = fields.BooleanField(default=True)

    # The Blueprint: List of steps, worker configs, etc.
    body = fields.JSONField()

    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "saga_definitions"
        # Enforce unique versions per name per tenant
        unique_together = (("namespace", "name", "version"),)


class CatalogArtifact(models.Model):
    """Content-addressed catalog document interned at step deploy."""

    id = fields.UUIDField(primary_key=True, default=uuid.uuid4)
    namespace = fields.CharField(max_length=50, default="default", db_index=True)
    kind = fields.CharField(
        max_length=32,
        description="Artifact kind: prompt | skill | policy | schema.",
    )
    content_hash = fields.CharField(
        max_length=64,
        description="SHA-256 hex of the interned body (canonical JSON or UTF-8 text).",
    )
    ref = fields.CharField(
        max_length=512,
        description="First-seen authored ref; informational only and never overwritten on hash hit.",
    )
    body = fields.JSONField(description="Interned document: prompt text or structured artifact.")
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "catalog_artifacts"
        unique_together = (("namespace", "kind", "content_hash"),)


class StepDefinition(models.Model):
    """Versioned reusable step capability (catalog entry; hydrated into sagas at start)."""

    id = fields.UUIDField(primary_key=True, default=uuid.uuid4)
    namespace = fields.CharField(max_length=50, default="default", db_index=True)
    name = fields.CharField(max_length=128)
    version = fields.CharField(max_length=50, default="0.0.1")
    is_active = fields.BooleanField(default=True)
    body = fields.JSONField()
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "step_definitions"
        unique_together = (("namespace", "name", "version"),)


class SagaStepInstance(models.Model):
    """The definition of an individual Saga step."""

    span_id = fields.CharField(primary_key=True, max_length=16)
    saga_trace_id = fields.CharField(max_length=32)
    namespace = fields.CharField(max_length=50, default="default", db_index=True)
    saga = fields.ForeignKeyField(
        "models.SagaInstance", related_name="steps", on_delete=fields.CASCADE
    )

    step_id = fields.CharField(max_length=128)
    step_name = fields.CharField(max_length=128)
    step_definition_name = fields.CharField(
        max_length=128,
        null=True,
        description="Catalog step name when materialized from a hydrated use: ref.",
    )
    step_definition_version = fields.CharField(
        max_length=50,
        null=True,
        description="Catalog step version when materialized from a hydrated use: ref.",
    )
    input_ports = fields.JSONField(
        default=dict,
        description=(
            "Frozen catalog input ports (required/description/schema) for schedule-time "
            "validation of resolved with values."
        ),
    )
    order_index = fields.IntField(
        description="Display/execution index; minted with forward_seq (not a stable blueprint id across loop iterations).",
    )
    forward_seq = fields.IntField(
        default=0,
        description="Monotonic execution sequence for schedule ASC / compensation DESC.",
    )
    loop_id = fields.CharField(
        max_length=128,
        null=True,
        description="Loop container id when this forward row belongs to a loop body.",
    )
    iteration = fields.IntField(
        null=True,
        description="1-based loop iteration for this forward row; null outside loops.",
    )
    idempotency_key = fields.CharField(max_length=128, unique=True)
    started_at = fields.DatetimeField(auto_now_add=True, db_index=True)
    end_time = fields.DatetimeField(
        null=True
    )  # Set when step reaches terminal state (reaper/audit)
    timeout_seconds = fields.IntField()
    max_turns = fields.IntField(
        default=25,
        description="Max LLM invocations for reason-step ReAct.",
    )
    max_step_tokens = fields.IntField(
        null=True,
        description=(
            "Optional reason-step token budget (provider total_tokens); "
            "null means unlimited at the step level."
        ),
    )
    max_completion_tokens = fields.IntField(
        null=True,
        description=(
            "Optional per-call LLM max_tokens for reason steps; null means no Warden override."
        ),
    )
    agent_adapter = fields.CharField(
        max_length=32,
        default="react",
        description="Reason-step execution strategy: react (ReAct + _submit) or simple (structured single turn).",
    )
    status = fields.CharEnumField(
        StepStatus,
        default=StepStatus.PENDING,
        max_length=50,
    )

    worker = fields.CharField(max_length=255)
    worker_version = fields.CharField(max_length=50)
    step_kind = fields.CharField(max_length=32)
    tools_allow = fields.JSONField[list[dict[str, Any]]](
        default=list,
        description="List of tool spec dicts from saga YAML tools.allow (name, optional schemas).",
    )
    tools_bind = fields.JSONField[list[str]](
        default=list,
        description=("Reason/react: list of ``with`` keys pinned onto MCP tool args (tools.bind)."),
    )
    resources_allow = fields.JSONField[list[Any]](
        default=list,
        description=(
            "List of resource spec dicts from saga YAML resources.allow "
            "(uri, optional description)."
        ),
    )
    skills_allow = fields.JSONField[list[dict[str, Any]]](
        default=list,
        description=(
            "List of skill spec dicts from saga YAML skills.allow "
            "(name under SKILLS_ROOT/<worker>/)."
        ),
    )
    skills_artifact_ids = fields.JSONField(
        null=True,
        description="Catalog skill artifact IDs pinned at materialize (same order as skills.allow).",
    )
    parameters_spec = fields.JSONField[dict[str, Any]](
        default=dict,
        description="Step ``with`` map: argument name → {from: JSONPath} or {value: literal}.",
    )
    resolved_arguments = fields.JSONField[dict[str, Any]](
        default=dict,
        description="Evaluated arguments passed to the worker after JSONPath resolution.",
    )
    prompt_ref = fields.CharField(max_length=512, null=True)
    prompt_artifact_id = fields.UUIDField(
        null=True,
        description="Catalog prompt artifact pin; worker/engine load the interned template by id.",
    )
    output_payload = fields.JSONField(
        null=True,
        description="STEP_COMPLETED/FAILED worker output object; business data under output.data when set.",
    )
    error_code = fields.CharField(
        max_length=64,
        null=True,
        description=(
            "Why the step (or the loop it ended) failed: an ErrorCode. Always set on FAILED. "
            "Explains only; the engine never decides by it."
        ),
    )
    error_details = fields.JSONField(
        null=True,
        description="Message and context that go with error_code.",
    )
    call_sent_at = fields.DatetimeField(
        null=True,
        description=(
            "When a worker last got permission to send a tool call for this step. Set before the "
            "call leaves and never cleared: null means that no tool was ever called."
        ),
    )
    call_sent_key = fields.CharField(
        max_length=128,
        null=True,
        description=(
            "idempotency_key of the command that sent that call. A commit or undo call is not "
            "sent again under the same key until an operator retries the step."
        ),
    )
    compensation_definition = fields.JSONField(
        null=True,
        description=(
            "Hydrated undo commit capability (worker, with, tools, timeout) frozen at saga "
            "start from the pinned catalog commit step."
        ),
    )
    compensation_definition_name = fields.CharField(
        max_length=128,
        null=True,
        description="Catalog undo commit step name pin (human-readable compensation.use).",
    )
    compensation_definition_version = fields.CharField(
        max_length=50,
        null=True,
        description="Catalog undo commit step version pin (compensation.version).",
    )
    output_schema_ref = fields.CharField(
        max_length=512,
        null=True,
        description="Authored output_schema path pin (human-readable).",
    )
    output_schema_artifact_id = fields.UUIDField(
        null=True,
        description="Catalog schema artifact pin; runtime loads the interned JSON Schema by id.",
    )
    policy_name = fields.CharField(max_length=128, null=True)
    policy_artifact_id = fields.UUIDField(
        null=True,
        description="Catalog policy artifact pin; runtime gates load interned CEL by id.",
    )
    hitl_required = fields.BooleanField(default=False)
    hitl_max_retries = fields.IntField(
        null=True,
        description="Max manual HITL retries from manifest; null means unlimited.",
    )
    hitl_retry_count = fields.IntField(
        default=0,
        description="Number of manual HITL retries already applied for this forward step.",
    )
    hitl_retry_guidance = fields.TextField(
        null=True,
        description="Default retry guidance from saga YAML; API may override per request.",
    )
    hitl_review_started_at = fields.DatetimeField(null=True)
    pending_review_payload = fields.JSONField(
        null=True,
        description="HITL review envelope shown to operators (output or arguments snapshot).",
    )
    on_failure_strategy = fields.CharField(
        max_length=32,
        default="auto_compensate",
        description=(
            "Post-failure strategy frozen at materialize: auto_compensate or await_operator."
        ),
    )
    when_cel = fields.TextField(
        null=True,
        description="Optional CEL schedule gate from saga manifest when.cel; evaluated before scheduling.",
    )
    facts_extractors = fields.JSONField[list[dict[str, Any]]](
        default=list,
        description="Tool-facts extractor specs from saga manifest facts block (reason steps).",
    )
    # When set, this row is a compensation execution for the forward step with this span_id.
    # Forward rows created at saga start have compensates_span_id NULL.
    compensates_span_id = fields.CharField(max_length=16, null=True, db_index=True)
    execution_timing = fields.JSONField(
        null=True,
        description="Merged worker/engine timing buckets (ms); never merged into saga context.",
    )
    pending_engine_timing = fields.JSONField(
        null=True,
        description="In-flight engine timing staging and dispatch perf_counter anchor.",
    )
    execution_usage = fields.JSONField(
        null=True,
        description="Worker LLM token usage (provider-reported); never merged into saga context.",
    )

    class Meta:
        table = "saga_step_instances"


class SagaInstance(models.Model):
    """The definition of an individual Saga."""

    trace_id = fields.CharField(primary_key=True, max_length=32)
    namespace = fields.CharField(max_length=50, default="default", db_index=True)

    definition_id = fields.CharField(max_length=128)
    definition_name = fields.CharField(
        max_length=128,
        null=True,
        description="Catalog saga name copied at start (survives definition hard-delete).",
    )
    definition_version = fields.CharField(
        max_length=50,
        null=True,
        description="Catalog saga version copied at start (survives definition hard-delete).",
    )
    status = fields.CharEnumField(SagaStatus, default=SagaStatus.PENDING, max_length=50)

    context = fields.JSONField[dict[str, Any]](default=dict)
    frozen_steps = fields.JSONField(
        null=True,
        description="Saga steps snapshot at start (delay-tail materialization source of truth).",
    )
    loop_definitions = fields.JSONField(
        null=True,
        description="Frozen loop metadata keyed by loop id (until.cel, body, max_iterations).",
    )
    loop_state = fields.JSONField(
        null=True,
        description="Orchestration cursor: next_blueprint_index, active_loop_id.",
    )
    start_idempotency_key = fields.CharField(max_length=256, null=True)
    parent_trace_id = fields.CharField(
        max_length=32,
        null=True,
        db_index=True,
        description="Parent saga trace_id when this instance was spawned by spawn_sagas.",
    )
    started_at = fields.DatetimeField(auto_now_add=True, db_index=True)

    class Meta:
        table = "saga_instances"
        unique_together = (
            ("namespace", "trace_id"),
            ("namespace", "definition_id", "start_idempotency_key"),
        )
        # Start idempotency lookup (migration 018 creates it partial: key IS NOT NULL).
        indexes = (("namespace", "start_idempotency_key"),)


class SagaChild(models.Model):
    """Link row from a parent spawn_sagas step to a child saga instance."""

    id = fields.UUIDField(primary_key=True, default=uuid.uuid4)
    namespace = fields.CharField(max_length=50, default="default")
    parent_trace_id = fields.CharField(max_length=32)
    spawn_step_id = fields.CharField(max_length=128)
    spawn_span_id = fields.CharField(max_length=16)
    item_id = fields.CharField(max_length=256)
    child_trace_id = fields.CharField(max_length=32)
    idempotency_key = fields.CharField(max_length=256, unique=True)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "saga_children"


class WorkerDefinition(models.Model):
    """Versioned worker agent configuration (manifest stored in body)."""

    id = fields.UUIDField(primary_key=True, default=uuid.uuid4)
    namespace = fields.CharField(max_length=50, default="default", db_index=True)
    name = fields.CharField(max_length=128)
    version = fields.CharField(max_length=50, default="0.0.1")
    is_active = fields.BooleanField(default=True)
    body = fields.JSONField()

    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "worker_definitions"
        unique_together = (("namespace", "name", "version"),)


class ProviderSecret(models.Model):
    """Stores encrypted API keys for tenants. Make sure to encrypt keys at
    rest."""

    id = fields.UUIDField(primary_key=True)
    namespace = fields.CharField(max_length=50, default="default", db_index=True)

    provider = fields.CharField(max_length=64)  # e.g. openai
    api_key = fields.CharField(max_length=512)

    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "provider_secrets"
        # Might want to unrestrict this later.
        unique_together = ("namespace", "provider")


class OutboxStatus(StrEnum):
    """Status of an outbox message for consumer processing."""

    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class OutboxEvent(models.Model):
    """
    Transactional outbox: single source of truth for all produced messages.
    Producers write here in the same DB transaction as domain changes.
    When idempotency_key is set, at most one row per
    (namespace, destination_topic, idempotency_key) is stored.
    """

    id = fields.UUIDField(primary_key=True, default=uuid.uuid4)
    namespace = fields.CharField(max_length=50, default="default", db_index=True)
    saga_trace_id = fields.CharField(max_length=32, db_index=True)
    step_span_id = fields.CharField(max_length=16)
    event_type = fields.CharField(max_length=128)
    destination_topic = fields.CharField(max_length=255, db_index=True)
    idempotency_key = fields.CharField(max_length=256, null=True)
    trace_context = fields.JSONField(
        default=dict,
        description="OpenTelemetry propagation carrier: string-keyed dict (e.g. traceparent).",
    )
    payload = fields.JSONField(
        description="Serialized command or saga event dict (JSON object) for the consumer handler.",
    )
    status = fields.CharEnumField(
        OutboxStatus, default=OutboxStatus.PENDING, max_length=32, db_index=True
    )
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "outbox_events"
        unique_together = (("namespace", "destination_topic", "idempotency_key"),)


class ProcessedCommand(models.Model):
    """Records idempotency_key of worker commands; claim-first prevents double execution.

    Row is created at start of handling (claim). When the worker reports a result, success
    or failure, result_emitted is set True in the same transaction as the outbox emit.
    Duplicate delivery hits IntegrityError on create and is skipped. The worker renews
    heartbeat_at while it works; rows with result_emitted=False and an old heartbeat_at
    are reaped so another worker can retry.
    """

    idempotency_key = fields.CharField(primary_key=True, max_length=256)
    namespace = fields.CharField(max_length=50, default="default", db_index=True)
    claim_token = fields.UUIDField(default=uuid.uuid4)
    result_emitted = fields.BooleanField(default=False)
    created_at = fields.DatetimeField(auto_now_add=True)
    heartbeat_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "processed_commands"


class ProcessedIngestEvent(models.Model):
    """Records event_dedup_key of engine ingest events already applied; re-delivery is no-op."""

    event_dedup_key = fields.CharField(primary_key=True, max_length=256)
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "processed_ingest_events"


class ProcessedOperatorRecovery(models.Model):
    """HTTP idempotency snapshot for operator retry-step / retry-compensation requests."""

    dedup_key = fields.CharField(primary_key=True, max_length=256)
    request_fingerprint = fields.CharField(max_length=128)
    response_json = fields.JSONField()
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "processed_operator_recoveries"
