"""
Resolves WorkerBlueprint (+ ProviderSecret) to an AgentAdapterPort implementation.
"""

from types import SimpleNamespace
from typing import Any

from common.agent_adapter import AgentAdapterPort
from common.models import ProviderSecret
from common.schemas.worker import WorkerBlueprint
from workers.adapters.builtin import BuiltinAdapter
from workers.adapters.external import ExternalAgentAdapter

ProviderCredential = ProviderSecret | SimpleNamespace


def resolve_adapter(
    worker_definition: WorkerBlueprint,
    secret: ProviderCredential,
    context: dict[str, Any] | None = None,
) -> AgentAdapterPort:
    """Return an AgentAdapterPort implementation for the given worker and secret.

    Args:
        worker_definition: Validated worker blueprint (adapter, model, prompts, etc.).
        secret: Provider API key/secret for the worker's provider.
        context: Optional context passed to the adapter (e.g. headers).

    Returns:
        ExternalAgentAdapter when the manifest sets ``agent``, else the named adapter.

    Raises:
        ValueError: If adapter name is unknown.
    """
    agent = getattr(worker_definition, "agent", None)
    if agent is not None:
        return ExternalAgentAdapter(
            worker_definition=worker_definition, agent=agent, context=context
        )
    adapter_name = str(getattr(worker_definition, "adapter", None) or "builtin").strip().lower()
    adapter_name = adapter_name or "builtin"
    if adapter_name == "builtin":
        return BuiltinAdapter(
            worker_definition=worker_definition,
            secret=secret,
            context=context,
        )
    raise ValueError(f"Unknown adapter {adapter_name!r}. Supported: builtin.")
