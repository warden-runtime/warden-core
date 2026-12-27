"""
Application configuration loaded from .env and environment.

Single source of truth for DB URL, topics, engine API, prompts root,
and telemetry. Env vars override .env file. Use get_settings() for access.
"""

from functools import lru_cache
from typing import Self

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """App config: DB, topics, engine API, prompts, telemetry. Load from .env + env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    db_url: str = Field(
        default="postgres://admin:password@127.0.0.1:5432/engine_db",
        description="PostgreSQL URL for Tortoise; set in production.",
    )
    topic_orchestrator_events: str = Field(
        default="engine-events",
        validation_alias="ENGINE_EVENTS_TOPIC",
        description="Topic for orchestrator/engine events.",
    )
    topic_worker_commands: str = Field(
        default="worker-commands",
        validation_alias="WORKER_COMMANDS_TOPIC",
        description="Topic for worker commands.",
    )
    engine_api_host: str = Field(
        default="127.0.0.1",
        description="Engine API bind host. Use 0.0.0.0 in Docker Compose for published ports.",
    )
    engine_api_port: int = Field(default=8000, description="Engine API bind port.")
    engine_openapi_enabled: bool = Field(
        default=True,
        validation_alias="ENGINE_OPENAPI_ENABLED",
        description="When false, disable /docs OpenAPI UI on the engine API.",
    )
    manifest_max_body_bytes: int = Field(
        default=2_097_152,
        validation_alias="MANIFEST_MAX_BODY_BYTES",
        description="Maximum POST /v1/manifests request body size in bytes (default 2 MiB).",
    )
    engine_url: str | None = Field(
        default=None,
        description="Engine API base URL (e.g. http://localhost:8000). Required for the warden CLI.",
    )
    prompts_root: str | None = Field(
        default=None,
        validation_alias="PROMPTS_ROOT",
        description=(
            "Base directory for reason-step Jinja templates; required on the engine "
            "when steps set prompt (register intern into catalog_artifacts)."
        ),
    )

    @field_validator("prompts_root", mode="before")
    @classmethod
    def _coerce_empty_prompts_root(cls, value: object) -> object:
        if value is None or value == "":
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    skills_root: str | None = Field(
        default=None,
        validation_alias="SKILLS_ROOT",
        description=(
            "Base directory for worker-scoped skill markdown files "
            "(SKILLS_ROOT/<worker_name>/<skill_id>.md); required on the engine "
            "when steps use skills.allow (register intern)."
        ),
    )

    @field_validator("skills_root", mode="before")
    @classmethod
    def _coerce_empty_skills_root(cls, value: object) -> object:
        if value is None or value == "":
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    policies_root: str | None = Field(
        default=None,
        validation_alias="POLICIES_ROOT",
        description=(
            "Base directory for policy YAML files (CEL); required on the engine "
            "when a step sets policy (register intern)."
        ),
    )
    schemas_root: str | None = Field(
        default=None,
        validation_alias="SCHEMAS_ROOT",
        description=(
            "Base directory for step output_schema JSON files; required on the engine "
            "when a step sets output_schema (register intern)."
        ),
    )
    env: str = Field(
        default="development",
        description="Deployment environment (e.g. development, production).",
    )
    otlp_endpoint: str | None = Field(
        default=None,
        validation_alias="OTLP_ENDPOINT",
        description=(
            "OTLP gRPC endpoint for traces (e.g. http://localhost:4317). "
            "When unset, the OpenTelemetry SDK default applies (including OTEL_EXPORTER_OTLP_ENDPOINT)."
        ),
    )
    otlp_insecure: bool = Field(
        default=True,
        validation_alias="OTLP_INSECURE",
        description="Use insecure gRPC channel for OTLP when true.",
    )
    logging_level: str = Field(
        default="INFO",
        validation_alias="LOGGING_LEVEL",
        description="Root logger level for engine/worker JSON logs (e.g. INFO, DEBUG).",
    )
    processed_command_stale_claim_seconds: int = Field(
        default=120,
        ge=60,
        validation_alias="WORKER_STALE_CLAIM_SECONDS",
        description=(
            "Unfinished claims not renewed for this long are reaped so another worker can "
            "take over. Running workers renew theirs several times within it."
        ),
    )
    processed_command_reap_interval_seconds: int = Field(
        default=60,
        ge=5,
        validation_alias="WORKER_CLAIM_REAP_INTERVAL_SECONDS",
        description="Background interval for batch reaping stale ProcessedCommand rows.",
    )
    outbox_stale_in_progress_seconds: int = Field(
        default=120,
        ge=60,
        validation_alias="OUTBOX_STALE_IN_PROGRESS_SECONDS",
        description=(
            "Outbox rows IN_PROGRESS and not updated for this long are reset to PENDING. "
            "Running workers keep the rows of their commands fresh."
        ),
    )
    outbox_reap_interval_seconds: int = Field(
        default=60,
        ge=5,
        validation_alias="OUTBOX_REAP_INTERVAL_SECONDS",
        description="Background interval for reaping stale IN_PROGRESS outbox rows.",
    )
    outbox_reap_batch_size: int = Field(
        default=20,
        ge=1,
        le=500,
        validation_alias="OUTBOX_REAP_BATCH_SIZE",
        description="Max outbox rows reaped per maintenance tick per topic.",
    )
    outbox_poll_interval_s: float = Field(
        default=1.0,
        gt=0,
        validation_alias="OUTBOX_POLL_INTERVAL_S",
        description=(
            "Postgres outbox consumer idle wait / safety-poll interval seconds. "
            "When OUTBOX_WAKE_ENABLED is false, sleep this long after an empty poll; "
            "when wake is on, this is the max wait for LISTEN/NOTIFY before polling again."
        ),
    )
    outbox_wake_enabled: bool = Field(
        default=False,
        validation_alias="OUTBOX_WAKE_ENABLED",
        description=(
            "When true, Postgres outbox consumers LISTEN for topic-scoped NOTIFY wakes "
            "instead of only sleeping between empty polls (safety poll still uses "
            "OUTBOX_POLL_INTERVAL_S)."
        ),
    )
    engine_max_in_flight: int = Field(
        default=4,
        ge=1,
        validation_alias="ENGINE_MAX_IN_FLIGHT",
        description=(
            "Max engine-events ingested concurrently per engine process (outbox consumer). "
            "Events of one saga are still applied one at a time, in order; concurrency is "
            "across sagas. Each in-flight event holds one DB connection for its transaction: "
            "keep below the engine's Postgres pool size (Tortoise default maxsize=5)."
        ),
    )
    worker_max_in_flight: int = Field(
        default=1,
        ge=1,
        validation_alias="WORKER_MAX_IN_FLIGHT",
        description="Max concurrent worker commands per process (Postgres consumer semaphore).",
    )
    worker_shutdown_grace_seconds: float = Field(
        default=20.0,
        ge=0,
        validation_alias="WORKER_SHUTDOWN_GRACE_SECONDS",
        description=(
            "How long running steps may finish after SIGTERM or SIGINT. The rest are stopped "
            "and handed to another worker."
        ),
    )
    gateway_url: str | None = Field(
        default=None,
        validation_alias="WARDEN_GATEWAY_URL",
        description=(
            "Address at which external agents reach this worker process, e.g. "
            "http://worker-0:8090. Must lead to this replica only. Unset: the worker opens "
            "no port and cannot run external agents."
        ),
    )
    gateway_host: str = Field(
        default="0.0.0.0",
        validation_alias="WARDEN_GATEWAY_HOST",
        description="Interface the worker listens on for external agents.",
    )
    gateway_port: int = Field(
        default=8090,
        ge=1,
        le=65535,
        validation_alias="WARDEN_GATEWAY_PORT",
        description="Port the worker listens on for external agents.",
    )
    hitl_review_timeout_seconds: int = Field(
        default=86400,
        ge=60,
        validation_alias="HITL_REVIEW_TIMEOUT_SECONDS",
        description="Max seconds a step may remain AWAITING_HUMAN before hitl.expired cleanup.",
    )
    outbox_max_payload_bytes: int = Field(
        default=262_144,
        ge=1024,
        validation_alias="OUTBOX_MAX_PAYLOAD_BYTES",
        description="Max JSON byte size for worker-commands outbox payloads before reject.",
    )
    llm_retry_enabled: bool = Field(
        default=True,
        validation_alias="WARDEN_LLM_RETRY_ENABLED",
        description="When true, worker LLM ainvoke calls use exponential backoff with jitter.",
    )
    llm_retry_max_attempts: int = Field(
        default=3,
        ge=1,
        validation_alias="WARDEN_LLM_RETRY_MAX_ATTEMPTS",
        description="Max LLM ainvoke attempts per call (including the first).",
    )
    llm_retry_base_delay_s: float = Field(
        default=1.0,
        gt=0,
        validation_alias="WARDEN_LLM_RETRY_BASE_DELAY_S",
        description="Base delay (seconds) for LLM retry exponential backoff.",
    )
    llm_retry_max_delay_s: float = Field(
        default=60.0,
        gt=0,
        validation_alias="WARDEN_LLM_RETRY_MAX_DELAY_S",
        description="Hard cap (seconds) on LLM retry sleep, including provider wait hints.",
    )
    llm_schema_retry_enabled: bool = Field(
        default=True,
        validation_alias="WARDEN_LLM_SCHEMA_RETRY_ENABLED",
        description=(
            "When true, reason steps re-invoke the LLM with validation feedback after "
            "OUTPUT_SCHEMA_VALIDATION_FAILED (distinct from transient WARDEN_LLM_RETRY_*)."
        ),
    )
    llm_schema_retry_max_attempts: int = Field(
        default=3,
        ge=1,
        validation_alias="WARDEN_LLM_SCHEMA_RETRY_MAX_ATTEMPTS",
        description=(
            "Max structured-output / _submit validation attempts per reason step "
            "(including the first)."
        ),
    )

    @model_validator(mode="after")
    def _validate_llm_retry_delays(self) -> Self:
        if self.llm_retry_max_delay_s < self.llm_retry_base_delay_s:
            msg = "llm_retry_max_delay_s must be >= llm_retry_base_delay_s"
            raise ValueError(msg)
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached app settings (loaded from .env and env on first call)."""
    return Settings()
