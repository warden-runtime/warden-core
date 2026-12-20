"""Hydrate stored saga authoring AST into an instance frozen_steps list."""

from __future__ import annotations

from typing import Any

from common.catalog_artifacts import parse_artifact_id
from common.catalog_errors import (
    CatalogDefinitionNotFoundError,
    InactiveCatalogDefinitionError,
)
from common.manifest_validation import manifest_validation_error
from common.models import StepDefinition
from common.schemas.saga import (
    CommitSagaStep,
    HydratedSagaBlueprint,
    JoinSagasStep,
    LoopAuthoringStep,
    LoopSagaStep,
    ReasonSagaStep,
    SagaAuthoringBlueprint,
    SagaStepRef,
    SpawnSagasStep,
)
from common.schemas.step import CommitStepBlueprint, ReasonStepBlueprint, parse_step_blueprint
from common.step_hydrate import hydrate_authoring_blueprint
from pydantic import ValidationError
from tortoise.expressions import Q


def _missing_step_error(
    *, namespace: str, name: str, version: str
) -> CatalogDefinitionNotFoundError:
    return CatalogDefinitionNotFoundError(
        kind="step",
        namespace=namespace,
        name=name,
        version=version,
        message=(
            f"Step definition {name!r}@{version} is not registered in namespace "
            f"{namespace!r}. Please register this step manifest first."
        ),
    )


def _step_blueprint_from_row(
    row: StepDefinition,
    *,
    namespace: str,
    name: str,
    version: str,
) -> ReasonStepBlueprint | CommitStepBlueprint:
    """Parse an active catalog row (raises for an inactive row or an invalid body)."""
    if not row.is_active:
        raise InactiveCatalogDefinitionError(
            kind="step", namespace=namespace, name=name, version=version
        )
    try:
        return parse_step_blueprint(row.body)
    except ValidationError as exc:
        raise manifest_validation_error(exc) from exc


async def load_step_blueprint(
    *,
    namespace: str,
    name: str,
    version: str,
) -> ReasonStepBlueprint | CommitStepBlueprint:
    """Load an active step definition blueprint from Postgres."""
    row = await StepDefinition.filter(
        namespace=namespace,
        name=name,
        version=version,
    ).first()
    if row is None:
        raise _missing_step_error(namespace=namespace, name=name, version=version)
    return _step_blueprint_from_row(row, namespace=namespace, name=name, version=version)


async def _load_step_rows(
    *,
    namespace: str,
    refs: list[tuple[str, str]],
) -> dict[tuple[str, str], StepDefinition]:
    """Catalog rows for ``refs`` keyed by ``(name, version)`` — one query for all refs."""
    if not refs:
        return {}
    match_any = Q(*(Q(name=name, version=version) for name, version in refs), join_type="OR")
    rows = await StepDefinition.filter(match_any, namespace=namespace)
    return {(row.name, row.version): row for row in rows}


def collect_authoring_step_refs(authoring: SagaAuthoringBlueprint) -> list[tuple[str, str]]:
    """Unique (name, version) pairs referenced by the authoring graph."""
    refs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for node in authoring.steps:
        batch: list[SagaStepRef] = []
        if isinstance(node, SagaStepRef):
            batch = [node]
        elif isinstance(node, LoopAuthoringStep):
            batch = list(node.steps)
        for ref in batch:
            key = (ref.use, ref.version)
            if key not in seen:
                seen.add(key)
                refs.append(key)
    return refs


def _authoring_data_from_body(
    *,
    body: dict[str, Any],
    namespace: str,
    name: str,
    version: str,
    description: str,
) -> dict[str, Any]:
    authoring_data = {
        "kind": "saga",
        "name": name,
        "namespace": namespace,
        "version": version,
        "description": description or body.get("description") or "",
        "steps": body.get("steps") if isinstance(body.get("steps"), list) else [],
    }
    for key in ("kind", "name", "namespace", "version", "description", "steps"):
        if key in body and body[key] is not None:
            authoring_data[key] = body[key]
    authoring_data["namespace"] = namespace
    return authoring_data


def _raise_catalog_step_errors(
    *,
    namespace: str,
    missing: list[str],
    inactive: list[str],
    missing_prefix: str,
    inactive_prefix: str,
) -> None:
    if missing:
        label = sorted(set(missing))[0]
        name, version = label.split("@", 1)
        raise CatalogDefinitionNotFoundError(
            kind="step",
            namespace=namespace,
            name=name,
            version=version,
            message=f"{missing_prefix}{sorted(set(missing))}",
        )
    if inactive:
        label = sorted(set(inactive))[0]
        name, version = label.split("@", 1)
        raise InactiveCatalogDefinitionError(
            kind="step",
            namespace=namespace,
            name=name,
            version=version,
            message=f"{inactive_prefix}{sorted(set(inactive))}",
        )


async def _ingest_catalog_step_refs(
    *,
    namespace: str,
    step_refs: list[tuple[str, str]],
    loaded: dict[tuple[str, str], ReasonStepBlueprint | CommitStepBlueprint],
) -> tuple[list[str], list[str]]:
    missing: list[str] = []
    inactive: list[str] = []
    rows = await _load_step_rows(namespace=namespace, refs=list(dict.fromkeys(step_refs)))
    for step_name, step_version in step_refs:
        row = rows.get((step_name, step_version))
        if row is None:
            missing.append(f"{step_name}@{step_version}")
            continue
        try:
            loaded[(step_name, step_version)] = _step_blueprint_from_row(
                row,
                namespace=namespace,
                name=step_name,
                version=step_version,
            )
        except InactiveCatalogDefinitionError:
            inactive.append(f"{step_name}@{step_version}")
    return missing, inactive


def _pending_compensation_refs(
    loaded: dict[tuple[str, str], ReasonStepBlueprint | CommitStepBlueprint],
    seen: set[tuple[str, str]],
) -> list[tuple[str, str]]:
    pending: list[tuple[str, str]] = []
    for blueprint in loaded.values():
        pin = blueprint.compensation
        if pin is None:
            continue
        key = (pin.use, pin.version)
        if key in seen:
            continue
        seen.add(key)
        pending.append(key)
    return pending


def _assert_undo_targets_are_commit_steps(
    loaded: dict[tuple[str, str], ReasonStepBlueprint | CommitStepBlueprint],
    pending_comp: list[tuple[str, str]],
) -> None:
    for name, version in pending_comp:
        undo = loaded.get((name, version))
        if undo is not None and undo.step_kind != "commit":
            raise ValueError(f"compensation step {name!r}@{version} must be a commit step")
        if undo is not None and undo.compensation is not None:
            raise ValueError(f"compensation step {name!r}@{version} must not declare compensation")


def _skill_ids_from_reason_step(step: ReasonSagaStep) -> list[str]:
    if not step.skills or not step.skills.allow:
        return []
    return [(skill.name or "").strip() for skill in step.skills.allow if (skill.name or "").strip()]


def _require_artifact_pin(*, present: bool, pin: Any, message: str) -> None:
    if present and parse_artifact_id(pin) is None:
        raise ValueError(message)


def _require_skill_pins(*, skill_ids: list[str], pins: list[Any] | None, message: str) -> None:
    if skill_ids and len(pins or []) != len(skill_ids):
        raise ValueError(message)


def assert_catalog_step_artifact_pins(
    blueprint: ReasonStepBlueprint | CommitStepBlueprint,
    *,
    label: str,
) -> None:
    """Saga deploy requires the interned pins written at step deploy."""
    if isinstance(blueprint, ReasonStepBlueprint):
        _require_artifact_pin(
            present=True,
            pin=blueprint.prompt_artifact_id,
            message=(
                f"{label} is missing prompt_artifact_id; redeploy the step so deploy intern "
                "can pin catalog_artifacts."
            ),
        )
        skill_ids = (
            [(s.name or "").strip() for s in blueprint.skills.allow if (s.name or "").strip()]
            if blueprint.skills
            else []
        )
        _require_skill_pins(
            skill_ids=skill_ids,
            pins=blueprint.skills_artifact_ids,
            message=(
                f"{label} skills_artifact_ids must match skills.allow after step deploy intern"
            ),
        )
    _require_artifact_pin(
        present=bool((blueprint.policy or "").strip()),
        pin=blueprint.policy_artifact_id,
        message=(
            f"{label} is missing policy_artifact_id; redeploy the step so deploy intern "
            "can pin catalog_artifacts."
        ),
    )
    _require_artifact_pin(
        present=bool((blueprint.output_schema or "").strip()),
        pin=blueprint.output_schema_artifact_id,
        message=(
            f"{label} is missing output_schema_artifact_id; redeploy the step so deploy intern "
            "can pin catalog_artifacts."
        ),
    )


def assert_hydrated_step_pins(step: ReasonSagaStep | CommitSagaStep, *, label: str) -> None:
    if isinstance(step, ReasonSagaStep):
        _require_artifact_pin(
            present=True,
            pin=step.prompt_artifact_id,
            message=f"{label} frozen step is missing prompt_artifact_id",
        )
        _require_skill_pins(
            skill_ids=_skill_ids_from_reason_step(step),
            pins=step.skills_artifact_ids,
            message=f"{label} frozen step skills_artifact_ids must match skills.allow",
        )
    _require_artifact_pin(
        present=bool((step.policy or "").strip()),
        pin=step.policy_artifact_id,
        message=f"{label} frozen step is missing policy_artifact_id",
    )
    _require_artifact_pin(
        present=bool((step.output_schema or "").strip()),
        pin=step.output_schema_artifact_id,
        message=f"{label} frozen step is missing output_schema_artifact_id",
    )


def assert_hydrated_blueprint_pins(blueprint: HydratedSagaBlueprint) -> None:
    """Start/spawn refuse catalog steps that were not interned at deploy."""
    for index, step in enumerate(blueprint.steps):
        if isinstance(step, LoopSagaStep):
            for body_i, body_step in enumerate(step.steps):
                assert_hydrated_step_pins(body_step, label=f"loop {step.id!r} body[{body_i}]")
            continue
        if isinstance(step, (SpawnSagasStep, JoinSagasStep)):
            continue
        assert_hydrated_step_pins(step, label=f"step {index}")


async def load_catalog_for_authoring(
    *,
    authoring: SagaAuthoringBlueprint,
    namespace: str,
) -> dict[tuple[str, str], ReasonStepBlueprint | CommitStepBlueprint]:
    """Load active step blueprints for saga ``use:`` refs and compensation undo pins."""
    loaded: dict[tuple[str, str], ReasonStepBlueprint | CommitStepBlueprint] = {}
    refs = collect_authoring_step_refs(authoring)
    missing, inactive = await _ingest_catalog_step_refs(
        namespace=namespace, step_refs=refs, loaded=loaded
    )
    _raise_catalog_step_errors(
        namespace=namespace,
        missing=missing,
        inactive=inactive,
        missing_prefix=(
            "This saga requires steps that are not registered. "
            "Please register these step manifests first: "
        ),
        inactive_prefix=(
            "This saga requires steps that are inactive. "
            "Re-activate them or pin an active version: "
        ),
    )

    pending_comp = _pending_compensation_refs(loaded, set(refs))
    if not pending_comp:
        return loaded
    missing, inactive = await _ingest_catalog_step_refs(
        namespace=namespace, step_refs=pending_comp, loaded=loaded
    )
    _raise_catalog_step_errors(
        namespace=namespace,
        missing=missing,
        inactive=inactive,
        missing_prefix=(
            "This saga requires compensation steps that are not registered. "
            "Please register these step manifests first: "
        ),
        inactive_prefix=(
            "This saga requires compensation steps that are inactive. "
            "Re-activate them or pin an active version: "
        ),
    )
    _assert_undo_targets_are_commit_steps(loaded, pending_comp)
    return loaded


async def hydrate_authoring_body_to_frozen_steps(
    *,
    body: dict[str, Any],
    namespace: str,
    name: str,
    version: str,
    description: str = "",
) -> list[dict[str, Any]]:
    """Parse authoring AST, resolve catalog steps, return executable frozen_steps list."""
    authoring_data = _authoring_data_from_body(
        body=body,
        namespace=namespace,
        name=name,
        version=version,
        description=description,
    )
    try:
        authoring = SagaAuthoringBlueprint.model_validate(authoring_data)
    except ValidationError as exc:
        raise manifest_validation_error(exc) from exc

    loaded = await load_catalog_for_authoring(authoring=authoring, namespace=namespace)

    def _resolve(step_name: str, step_version: str) -> ReasonStepBlueprint | CommitStepBlueprint:
        return loaded[(step_name, step_version)]

    try:
        hydrated = hydrate_authoring_blueprint(authoring, resolve_step=_resolve)
    except ValidationError as exc:
        raise manifest_validation_error(exc) from exc

    assert_hydrated_blueprint_pins(hydrated)
    payload = hydrated.model_dump(mode="json", by_alias=True, exclude_none=True)
    steps = payload.get("steps")
    if not isinstance(steps, list):
        raise ValueError("Hydrated saga body must contain a steps list")
    return [s for s in steps if isinstance(s, dict)]
