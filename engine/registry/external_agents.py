"""Reject step settings that an external agent's worker cannot honour."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from common.schemas.saga import DEFAULT_AGENT_ADAPTER, DEFAULT_MAX_TURNS

if TYPE_CHECKING:
    from collections.abc import Mapping

# Step field -> value it has when the author left it out.
_BUILTIN_LOOP_SETTINGS: dict[str, Any] = {
    "agent_adapter": DEFAULT_AGENT_ADAPTER,
    "max_turns": DEFAULT_MAX_TURNS,
    "max_step_tokens": None,
    "max_completion_tokens": None,
}


def reject_builtin_loop_settings(step: Any, *, worker_body: Mapping[str, Any], label: str) -> None:
    """Raise when a step sets a limit Warden could not enforce on its external agent.

    Raises:
        ValueError: The worker has ``agent`` and the step configures the built-in loop.
    """
    if not worker_body.get("agent"):
        return
    used = [
        name.replace("agent_adapter", "agent-adapter")
        for name, default in _BUILTIN_LOOP_SETTINGS.items()
        if getattr(step, name, default) != default
    ]
    if used:
        raise ValueError(
            f"{label} sets {', '.join(used)}, but worker {step.worker}@{step.worker_version} "
            "runs an external agent. Warden cannot see its model calls, so these would not "
            "be enforced; remove them. timeout_seconds still applies."
        )
