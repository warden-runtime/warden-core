"""The error for a tool call that Warden turned down before anything was called."""

from __future__ import annotations

from common.agent_adapter import ExecutionStepError


class ToolCallRefused(ExecutionStepError):
    """The caller asked for something this step does not allow; nothing was called.

    An agent can read the message and do something else. A commit step cannot, so there
    it fails the step.
    """
