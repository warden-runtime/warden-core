"""Agent adapters implementing common.agent_adapter.AgentAdapterPort."""

from typing import TYPE_CHECKING, Any

from common.agent_adapter import AgentAdapterPort

if TYPE_CHECKING:
    from workers.adapters.builtin import BuiltinAdapter

__all__ = [
    "AgentAdapterPort",
    "BuiltinAdapter",
]


def __getattr__(name: str) -> Any:
    if name == "BuiltinAdapter":
        from workers.adapters.builtin import BuiltinAdapter as _BuiltinAdapter

        return _BuiltinAdapter
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
