"""Claim ownership checks for worker command idempotency rows."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from uuid import UUID

    from tortoise.backends.base.client import BaseDBAsyncClient

from tortoise.expressions import Q, Subquery

from common.models import (
    OutboxEvent,
    OutboxStatus,
    ProcessedCommand,
    SagaStepInstance,
    StepStatus,
)
from common.outbox_timestamps import utc_now
from common.topics import TOPIC_WORKER_COMMANDS

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClaimResult:
    """Outcome of attempting to claim a worker command idempotency key."""

    claimed: bool
    claim_token: UUID | None = None
    handler_started_at: datetime | None = None


def _naive_to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def log_claim_superseded(
    *,
    idempotency_key: str,
    claim_token: UUID,
    handler_started_at: datetime,
    claim_created_at: datetime | None,
) -> None:
    now = datetime.now(UTC)
    handler_start = _naive_to_utc(handler_started_at)
    execution_duration_s = (now - handler_start).total_seconds()
    claim_age_s = (
        (now - _naive_to_utc(claim_created_at)).total_seconds()
        if claim_created_at is not None
        else execution_duration_s
    )
    logger.warning(
        "claim_superseded idempotency_key=%s claim_token=%s execution_duration_s=%.1f claim_age_s=%.1f",
        idempotency_key,
        claim_token,
        execution_duration_s,
        claim_age_s,
    )


async def claim_still_owned(
    *,
    idempotency_key: str,
    claim_token: UUID,
    conn: BaseDBAsyncClient | None = None,
) -> ProcessedCommand | None:
    query = ProcessedCommand.filter(
        idempotency_key=idempotency_key,
        claim_token=claim_token,
        result_emitted=False,
    )
    return await (query.using_db(conn) if conn is not None else query).first()


async def record_call_sent(
    *, step_span_id: str, idempotency_key: str, claim_token: UUID, may_repeat: bool
) -> bool:
    """Record on the step that a tool call is about to leave. False: it must not.

    Unless the call ``may_repeat``, it is also refused when this command already sent one: a
    worker that had the command before got that far and never reported what came of it.

    The one statement checks that the step is still open for this command and that this worker
    still holds the claim. The engine locks the same row to close a step, so either it sees the
    record, or the call is never sent.
    """
    held_command = ProcessedCommand.filter(
        idempotency_key=idempotency_key,
        claim_token=claim_token,
        result_emitted=False,
    ).values("idempotency_key")
    open_step = SagaStepInstance.filter(
        span_id=step_span_id,
        idempotency_key__in=Subquery(held_command),
        status__in=[StepStatus.IN_PROGRESS, StepStatus.COMPENSATING],
    )
    if not may_repeat:
        open_step = open_step.filter(
            Q(call_sent_key__isnull=True) | Q(call_sent_key__not=idempotency_key)
        )
    return bool(await open_step.update(call_sent_at=utc_now(), call_sent_key=idempotency_key))


async def call_already_sent(*, step_span_id: str, idempotency_key: str) -> bool:
    """Whether this command sent a call and its step is still waiting for the result."""
    return await SagaStepInstance.filter(
        span_id=step_span_id,
        idempotency_key=idempotency_key,
        call_sent_key=idempotency_key,
        status__in=[StepStatus.IN_PROGRESS, StepStatus.COMPENSATING],
    ).exists()


async def renew_claim(*, idempotency_key: str, claim_token: UUID, namespace: str) -> bool:
    """Keep the claim and its outbox row from being reaped. False when the claim is gone.

    Two statements, no transaction: the reaper locks these rows in the opposite order.
    """
    now = utc_now()
    owned = await ProcessedCommand.filter(
        idempotency_key=idempotency_key,
        claim_token=claim_token,
        result_emitted=False,
    ).update(heartbeat_at=now)
    if not owned:
        return False
    await OutboxEvent.filter(
        namespace=namespace,
        destination_topic=TOPIC_WORKER_COMMANDS,
        idempotency_key=idempotency_key,
        status=OutboxStatus.IN_PROGRESS,
    ).update(updated_at=now)
    return True


async def release_unfinished_claim(*, idempotency_key: str, claim_token: UUID) -> bool:
    """Give up the claim so another worker can take the command. False if it was not held."""
    deleted = await ProcessedCommand.filter(
        idempotency_key=idempotency_key,
        claim_token=claim_token,
        result_emitted=False,
    ).delete()
    return bool(deleted)


async def mark_claim_result_emitted(
    *,
    idempotency_key: str,
    claim_token: UUID,
    handler_started_at: datetime,
    conn: BaseDBAsyncClient,
) -> bool:
    """Mark claim finished. Returns False when a reaper or retry superseded this worker."""
    updated = (
        await ProcessedCommand.filter(
            idempotency_key=idempotency_key,
            claim_token=claim_token,
            result_emitted=False,
        )
        .using_db(conn)
        .update(result_emitted=True)
    )
    if updated:
        return True
    row = await ProcessedCommand.filter(idempotency_key=idempotency_key).using_db(conn).first()
    log_claim_superseded(
        idempotency_key=idempotency_key,
        claim_token=claim_token,
        handler_started_at=handler_started_at,
        claim_created_at=row.created_at if row is not None else None,
    )
    return False
