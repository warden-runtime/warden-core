"""Compensation eligibility helpers (kernel-safe; no enterprise imports)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from common.models import SagaStepInstance

from tortoise.expressions import Q

from common.models import StepStatus

# A spawn creates its children in the transaction that leaves it in one of these.
_SPAWNED_STATUSES: frozenset[StepStatus] = frozenset({StepStatus.COMPLETED, StepStatus.IN_PROGRESS})


def _forward_has_compensation_pin(forward: SagaStepInstance) -> bool:
    """True when a worker step declared an undo path (catalog pin and/or hydrated spec)."""
    name = getattr(forward, "compensation_definition_name", None)
    if isinstance(name, str) and name.strip():
        return True
    return forward.compensation_definition is not None


def forward_step_has_compensation(forward: SagaStepInstance) -> bool:
    """True when the forward step needs compensation handling on failure unwind.

    ``spawn_sagas`` always participates (engine awaits children). ``join_sagas`` is a
    no-op skip. Worker steps use the declared compensation pin / hydrated undo spec.
    """
    if forward.step_kind == "spawn_sagas":
        return True
    if forward.step_kind == "join_sagas":
        return False
    return _forward_has_compensation_pin(forward)


def forward_may_have_acted(forward: SagaStepInstance) -> bool:
    """Whether the step may have changed anything outside Warden. Read from records only.

    How the step ended plays no part: a failed step whose call was sent may have acted, and a
    step that never sent one has not.
    """
    if forward.step_kind == "spawn_sagas":
        return forward.status in _SPAWNED_STATUSES
    return forward.call_sent_at is not None


def forward_needs_undo(forward: SagaStepInstance) -> bool:
    """The one rule for what a rollback undoes."""
    return forward_step_has_compensation(forward) and forward_may_have_acted(forward)


def compensation_candidate_q() -> Q:
    """SQL form of ``forward_needs_undo``.

    Lets the LIFO walk ask the database for the next row that actually needs undo work instead
    of loading every forward row in between. Keep in sync with the predicates above
    (parity is asserted in ``tests/unit/test_compensation_skip.py``).
    """
    spawned = Q(
        step_kind="spawn_sagas", status__in=sorted(status.value for status in _SPAWNED_STATUSES)
    )
    undo_declared = Q(compensation_definition__isnull=False) | Q(
        compensation_definition_name__isnull=False
    )
    sent = (
        undo_declared
        & Q(call_sent_at__isnull=False)
        & ~Q(step_kind__in=["spawn_sagas", "join_sagas"])
    )
    return spawned | sent


def undo_spec_from_forward(forward: SagaStepInstance) -> dict[str, Any]:
    """Hydrated undo commit capability frozen on the forward row."""
    raw = forward.compensation_definition
    return raw if isinstance(raw, dict) else {}


def undo_timeout_seconds(comp_def: dict[str, Any], *, fallback: int) -> int:
    raw = comp_def.get("timeout_seconds")
    if raw is None:
        return int(fallback)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return int(fallback)


def undo_max_turns(comp_def: dict[str, Any]) -> int:
    raw = comp_def.get("max_turns")
    if raw is None:
        return 1
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 1
    return value if value >= 1 else 1


def undo_catalog_pin(
    forward: SagaStepInstance,
    comp_def: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Catalog undo step name/version from pin columns, else hydrated spec."""
    name = getattr(forward, "compensation_definition_name", None)
    version = getattr(forward, "compensation_definition_version", None)
    spec = comp_def if isinstance(comp_def, dict) else undo_spec_from_forward(forward)
    if not (isinstance(name, str) and name.strip()):
        raw_name = spec.get("step_definition_name")
        name = raw_name if isinstance(raw_name, str) and raw_name.strip() else None
    if not (isinstance(version, str) and version.strip()):
        raw_version = spec.get("step_definition_version")
        version = raw_version if isinstance(raw_version, str) and raw_version.strip() else None
    return name, version


def _normalize_spec_list(items: object, *, fallback_key: str) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    return [s if isinstance(s, dict) else {fallback_key: str(s)} for s in items]


def compensation_tool_resource_specs(
    comp_def: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    comp_tools = comp_def.get("tools") or {}
    tool_allow = comp_tools.get("allow", []) if isinstance(comp_tools, dict) else []
    comp_resources = comp_def.get("resources") or {}
    resource_allow = comp_resources.get("allow", []) if isinstance(comp_resources, dict) else []
    return (
        _normalize_spec_list(tool_allow, fallback_key="name"),
        _normalize_spec_list(resource_allow, fallback_key="uri"),
    )
