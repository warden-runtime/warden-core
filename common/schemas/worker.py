from enum import StrEnum
from typing import Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator


class ModelProvider(StrEnum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    AZURE = "azure"
    LOCAL = "local"
    MOCK = "mock"


class MCPServerConfig(BaseModel):
    name: str
    transport: Literal["streamable_http", "stdio"] = "streamable_http"
    url: str | None = None  # streamable_http: MCP HTTP endpoint
    command: str | None = None  # stdio: local binary execution
    args: list[str] = Field(default_factory=list)  # stdio: arguments to command
    cwd: str | None = None  # stdio: working directory for the process
    env: dict[str, str] | None = None  # stdio: environment variables for the process
    headers: dict[str, str] | None = None  # streamable_http: HTTP headers (e.g. Authorization)

    @field_validator("transport", mode="before")
    @classmethod
    def reject_legacy_sse(cls, value: object) -> object:
        if isinstance(value, str) and value.lower() == "sse":
            raise ValueError("transport 'sse' was removed; use 'streamable_http'")
        return value

    @model_validator(mode="after")
    def validate_transport_fields(self) -> Self:
        if self.transport == "streamable_http":
            if not (self.url and str(self.url).strip()):
                raise ValueError("streamable_http transport requires a non-empty url")
        elif self.transport == "stdio":
            if not (self.command and str(self.command).strip()):
                raise ValueError("stdio transport requires a non-empty command")
        return self


class ExternalAgentConfig(BaseModel):
    """An agent that runs as its own service (``design/external-agent-contract.md``)."""

    model_config = ConfigDict(extra="forbid")

    url: str
    auth_env: str | None = Field(
        default=None,
        description="Worker environment variable whose value is sent as a bearer token.",
    )

    @field_validator("url")
    @classmethod
    def http_url(cls, value: str) -> str:
        url = value.strip()
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("agent.url must be an http(s) URL")
        if parts.username or parts.password:
            raise ValueError("agent.url must not contain credentials; use agent.auth_env")
        return url


class WorkerBlueprint(BaseModel):
    kind: Literal["worker"]
    name: str  # The unique slug used by Sagas (e.g., "fraud-analyst")
    namespace: str = "default"
    version: str
    description: str | None = None

    # Runs reason steps in place of the built-in loop; brings its own model.
    agent: ExternalAgentConfig | None = None

    # Model Configuration (built-in loop only; required without ``agent``)
    provider: ModelProvider | None = None
    model_name: str | None = None  # e.g., "gpt-4o" or "llama-3-70b"
    temperature: float | None = None  # None: 0 where the model allows choosing

    # The "Soul" of the Agent
    system_prompt: str = ""

    tool_sources: list[MCPServerConfig] = Field(default_factory=list)
    adapter: str = "builtin"

    model_config = ConfigDict(use_enum_values=True)

    @model_validator(mode="after")
    def validate_agent_or_model(self) -> Self:
        """Exactly one of the two brains is configured."""
        model_fields = ("provider", "model_name", "temperature")
        if self.agent is not None:
            used = [name for name in model_fields if getattr(self, name) is not None]
            if used:
                raise ValueError(
                    f"{', '.join(used)} cannot be combined with agent: "
                    "an external agent chooses its own model"
                )
            return self
        missing = [name for name in ("provider", "model_name") if getattr(self, name) is None]
        if "system_prompt" not in self.model_fields_set:
            missing.append("system_prompt")
        if missing:
            raise ValueError(f"{', '.join(missing)} required unless agent is set")
        return self

    @model_validator(mode="after")
    def validate_mock_model_name(self) -> Self:
        if self.provider == ModelProvider.MOCK and not str(self.model_name).strip():
            raise ValueError("mock provider requires a non-empty model_name (demo script label)")
        return self

    @model_validator(mode="after")
    def reject_unsupported_temperature(self) -> Self:
        if self.provider == ModelProvider.ANTHROPIC and self.temperature is not None:
            raise ValueError("temperature is not supported for provider 'anthropic'; remove it")
        return self


_WORKER_BLUEPRINT_ADAPTER: TypeAdapter[WorkerBlueprint] = TypeAdapter(WorkerBlueprint)


def parse_worker_blueprint(data: Any) -> WorkerBlueprint:
    """Validate a worker mapping (YAML/JSON / stored body) into a WorkerBlueprint."""
    return _WORKER_BLUEPRINT_ADAPTER.validate_python(data)
