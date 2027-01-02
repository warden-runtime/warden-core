"""Content-addressed catalog artifacts interned at step deploy."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import TYPE_CHECKING, Any, Literal

from tortoise.exceptions import IntegrityError

from common.models import CatalogArtifact
from common.utils import hash_canonical_dict

if TYPE_CHECKING:
    from tortoise.backends.base.client import BaseDBAsyncClient

ArtifactKind = Literal["prompt", "skill", "policy", "schema"]


def parse_artifact_id(value: Any) -> uuid.UUID | None:
    """Normalize a pin id from a UUID, string, or missing value."""
    if value is None or value == "":
        return None
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str):
        try:
            return uuid.UUID(value)
        except ValueError:
            return None
    return None


def hash_prompt_body(text: str) -> str:
    """SHA-256 hex of interned prompt text (UTF-8)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_document_body(body: dict[str, Any]) -> str:
    """SHA-256 hex of a structured interned document."""
    return hash_canonical_dict(body)


def prompt_body_text(body: Any) -> str:
    """Extract interned prompt text from a stored JSON body."""
    if isinstance(body, str):
        return body
    if isinstance(body, dict) and isinstance(body.get("text"), str):
        return body["text"]
    raise ValueError("prompt artifact body must be a string or {text: string}")


def _content_hash(*, kind: ArtifactKind, body: Any) -> str:
    if kind == "prompt":
        return hash_prompt_body(prompt_body_text(body))
    if not isinstance(body, dict):
        raise ValueError(f"{kind} artifacts must intern a JSON object body")
    return hash_document_body(body)


async def intern_artifact(
    *,
    namespace: str,
    kind: ArtifactKind,
    ref: str,
    body: Any,
    persist: bool = True,
    conn: BaseDBAsyncClient | None = None,
) -> uuid.UUID | None:
    """Upsert by ``(namespace, kind, content_hash)``; never overwrite ``ref`` on a hit.

    Dry-run intern (``persist=False``) hashes and returns ``None`` without writing.
    """
    digest = _content_hash(kind=kind, body=body)
    if kind == "prompt":
        body = {"text": prompt_body_text(body)}
    if not persist:
        return None
    lookup = {"namespace": namespace, "kind": kind, "content_hash": digest}
    qs = CatalogArtifact.filter(**lookup)
    if conn is not None:
        qs = qs.using_db(conn)
    existing = await qs.first()
    if existing is not None:
        return existing.id
    create_kwargs: dict[str, Any] = {
        **lookup,
        "ref": ref,
        "body": body,
    }
    if conn is not None:
        create_kwargs["using_db"] = conn
    try:
        row = await CatalogArtifact.create(**create_kwargs)
    except IntegrityError:
        raced = CatalogArtifact.filter(**lookup)
        if conn is not None:
            raced = raced.using_db(conn)
        existing = await raced.first()
        if existing is None:
            raise
        return existing.id
    return row.id


async def load_artifact(
    artifact_id: Any,
    *,
    kind: ArtifactKind | None = None,
    conn: BaseDBAsyncClient | None = None,
) -> CatalogArtifact | None:
    """Load one interned artifact by pin id."""
    parsed = parse_artifact_id(artifact_id)
    if parsed is None:
        return None
    qs = CatalogArtifact.filter(id=parsed)
    if kind is not None:
        qs = qs.filter(kind=kind)
    if conn is not None:
        qs = qs.using_db(conn)
    return await qs.first()


async def load_prompt_template(step: Any, *, conn: BaseDBAsyncClient | None = None) -> str:
    """Return interned prompt text for a step pin."""
    row = await load_artifact(getattr(step, "prompt_artifact_id", None), kind="prompt", conn=conn)
    if row is None:
        raise ValueError(
            f"Step {getattr(step, 'span_id', '?')} has no prompt artifact pin; "
            "step deploy must intern the prompt template."
        )
    try:
        text = prompt_body_text(row.body)
    except ValueError as e:
        raise ValueError(
            f"Step {getattr(step, 'span_id', '?')} prompt artifact {row.id} has an invalid body."
        ) from e
    if text.strip():
        return text
    raise ValueError(
        f"Step {getattr(step, 'span_id', '?')} prompt artifact {row.id} has an empty body."
    )


async def load_skills_definitions(
    step: Any, *, conn: BaseDBAsyncClient | None = None
) -> list[dict[str, Any]]:
    """Load interned skill documents in pin order."""
    raw_ids = getattr(step, "skills_artifact_ids", None)
    if not isinstance(raw_ids, list) or not raw_ids:
        return []
    parsed: list[uuid.UUID] = []
    for item in raw_ids:
        pin = parse_artifact_id(item)
        if pin is None:
            raise ValueError(f"Step {getattr(step, 'span_id', '?')} has an invalid skill pin")
        parsed.append(pin)
    qs = CatalogArtifact.filter(id__in=parsed, kind="skill")
    if conn is not None:
        qs = qs.using_db(conn)
    rows = await qs
    by_id = {row.id: row for row in rows}
    docs: list[dict[str, Any]] = []
    for pin in parsed:
        row = by_id.get(pin)
        if row is None or not isinstance(row.body, dict):
            raise ValueError(
                f"Step {getattr(step, 'span_id', '?')} skill artifact {pin} is missing"
            )
        docs.append(row.body)
    return docs


async def load_policy_definition_for_step(
    step: Any, *, conn: BaseDBAsyncClient | None = None
) -> dict[str, Any] | None:
    """Load interned policy dict ``{name, version, cel}`` from the step pin."""
    return await load_policy_definition(getattr(step, "policy_artifact_id", None), conn=conn)


async def load_policy_definition(
    artifact_id: Any, *, conn: BaseDBAsyncClient | None = None
) -> dict[str, Any] | None:
    """Load interned policy dict ``{name, version, cel}``."""
    pin = parse_artifact_id(artifact_id)
    if pin is None:
        return None
    row = await load_artifact(pin, kind="policy", conn=conn)
    if row is None or not isinstance(row.body, dict):
        return None
    return row.body


async def load_output_schema_for_step(
    step: Any, *, conn: BaseDBAsyncClient | None = None
) -> dict[str, Any] | None:
    """Load interned output JSON Schema from the step pin."""
    pin = parse_artifact_id(getattr(step, "output_schema_artifact_id", None))
    if pin is None:
        return None
    row = await load_artifact(pin, kind="schema", conn=conn)
    if row is None or not isinstance(row.body, dict):
        raise ValueError(
            f"Step {getattr(step, 'span_id', '?')} output schema artifact {pin} is missing"
        )
    return row.body


def interned_policy_body(artifact: Any) -> dict[str, str]:
    """Canonical policy intern payload matching the previous start freeze."""
    return {
        "name": artifact.name,
        "version": artifact.version,
        "cel": artifact.cel_source,
    }


def json_ready(value: Any) -> Any:
    """Round-trip through JSON for JSONField-safe intern bodies."""
    return json.loads(json.dumps(value))


def _pin_field(artifact_id: uuid.UUID | None, field: str) -> dict[str, str]:
    if artifact_id is None:
        return {}
    return {field: str(artifact_id)}


async def _intern_schema_pin(
    *,
    blueprint: Any,
    schemas_root: str | None,
    persist: bool,
    conn: BaseDBAsyncClient | None,
) -> dict[str, str]:
    from common.saga_assets import load_output_schema

    schema_ref = (getattr(blueprint, "output_schema", None) or "").strip()
    if not schema_ref:
        return {}
    schema = await load_output_schema(schemas_root=schemas_root, ref=schema_ref)
    if not schema:
        return {}
    schema_id = await intern_artifact(
        namespace=blueprint.namespace,
        kind="schema",
        ref=schema_ref,
        body=json_ready(schema),
        persist=persist,
        conn=conn,
    )
    return _pin_field(schema_id, "output_schema_artifact_id")


async def _intern_policy_pin(
    *,
    blueprint: Any,
    policies_root: str | None,
    persist: bool,
    conn: BaseDBAsyncClient | None,
) -> dict[str, str]:
    from common.policy.loader import load_policy_artifact

    policy_ref = (getattr(blueprint, "policy", None) or "").strip()
    if not policy_ref:
        return {}
    artifact = await load_policy_artifact(policies_root=policies_root, policy_name=policy_ref)
    policy_id = await intern_artifact(
        namespace=blueprint.namespace,
        kind="policy",
        ref=policy_ref,
        body=interned_policy_body(artifact),
        persist=persist,
        conn=conn,
    )
    return _pin_field(policy_id, "policy_artifact_id")


async def _intern_prompt_pin(
    *,
    blueprint: Any,
    prompts_root: str | None,
    persist: bool,
    conn: BaseDBAsyncClient | None,
) -> dict[str, str]:
    import asyncio

    from common.prompts import freeze_prompt_definition

    prompt_ref = (getattr(blueprint, "prompt", None) or "").strip()
    if not prompts_root or not str(prompts_root).strip():
        raise ValueError(
            "prompts_root is not configured; set PROMPTS_ROOT to intern reason-step prompts."
        )
    frozen = await asyncio.to_thread(
        freeze_prompt_definition, str(prompts_root).strip(), prompt_ref
    )
    prompt_id = await intern_artifact(
        namespace=blueprint.namespace,
        kind="prompt",
        ref=prompt_ref,
        body=frozen,
        persist=persist,
        conn=conn,
    )
    return _pin_field(prompt_id, "prompt_artifact_id")


def _skill_ids_from_blueprint(blueprint: Any) -> list[str]:
    skills = getattr(blueprint, "skills", None)
    allow = getattr(skills, "allow", None) if skills is not None else None
    if not allow:
        return []
    return [(skill.name or "").strip() for skill in allow if (skill.name or "").strip()]


async def _intern_one_skill(
    *,
    blueprint: Any,
    skills_root: str,
    skill_id: str,
    persist: bool,
    conn: BaseDBAsyncClient | None,
) -> uuid.UUID | None:
    import asyncio

    from common.skills import (
        SkillLoadError,
        assert_skill_document_complete,
        load_skill_document,
        skill_document_to_definition,
    )

    try:
        doc = await asyncio.to_thread(load_skill_document, skills_root, blueprint.worker, skill_id)
        assert_skill_document_complete(doc, skill_id=skill_id)
    except SkillLoadError as e:
        raise ValueError(f"skill {skill_id!r} cannot be interned: {e.message}") from e
    return await intern_artifact(
        namespace=blueprint.namespace,
        kind="skill",
        ref=f"{blueprint.worker}/{skill_id}",
        body=json_ready(skill_document_to_definition(doc)),
        persist=persist,
        conn=conn,
    )


async def _intern_skill_pins(
    *,
    blueprint: Any,
    skills_root: str | None,
    persist: bool,
    conn: BaseDBAsyncClient | None,
) -> dict[str, list[str]]:
    skill_ids = _skill_ids_from_blueprint(blueprint)
    if not skill_ids:
        return {}
    if not skills_root or not str(skills_root).strip():
        raise ValueError("skills_root is not configured; set SKILLS_ROOT to intern skill payloads.")
    root = str(skills_root).strip()
    skill_pins: list[str] = []
    for skill_id in skill_ids:
        interned = await _intern_one_skill(
            blueprint=blueprint,
            skills_root=root,
            skill_id=skill_id,
            persist=persist,
            conn=conn,
        )
        if interned is not None:
            skill_pins.append(str(interned))
    if not persist:
        return {}
    return {"skills_artifact_ids": skill_pins}


async def intern_step_blueprint_artifacts(
    *,
    blueprint: Any,
    prompts_root: str | None,
    skills_root: str | None,
    policies_root: str | None,
    schemas_root: str | None,
    persist: bool,
    conn: BaseDBAsyncClient | None = None,
) -> dict[str, Any]:
    """Read disk artifacts, intern them, and return pin fields for the stored step body."""
    from common.schemas.step import ReasonStepBlueprint

    pins: dict[str, Any] = {}
    pins.update(
        await _intern_schema_pin(
            blueprint=blueprint, schemas_root=schemas_root, persist=persist, conn=conn
        )
    )
    pins.update(
        await _intern_policy_pin(
            blueprint=blueprint, policies_root=policies_root, persist=persist, conn=conn
        )
    )
    if not isinstance(blueprint, ReasonStepBlueprint):
        return pins
    pins.update(
        await _intern_prompt_pin(
            blueprint=blueprint, prompts_root=prompts_root, persist=persist, conn=conn
        )
    )
    pins.update(
        await _intern_skill_pins(
            blueprint=blueprint, skills_root=skills_root, persist=persist, conn=conn
        )
    )
    return pins
