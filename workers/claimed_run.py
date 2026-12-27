"""Run a step's work while its claim is held and its time has not run out."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from common.agent_adapter import ExecutionStepError
from common.config import get_settings
from common.messaging.protocols import DeliveryLostError
from common.processed_command_claim import (
    claim_still_owned,
    release_unfinished_claim,
    renew_claim,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from uuid import UUID

logger = logging.getLogger(__name__)

T = TypeVar("T")

STEP_TIMEOUT = "STEP_TIMEOUT"

# How long stopped work may spend closing its connections before it is left behind.
_STOP_GRACE_S = 10.0
_BEATS_PER_STALE_WINDOW = 4


class ClaimLostError(DeliveryLostError):
    """Another worker may own the command now, so this one must not report a result."""


@dataclass(frozen=True)
class HeldClaim:
    """The claim a worker took on one command."""

    idempotency_key: str
    claim_token: UUID
    namespace: str
    lost: asyncio.Event = field(default_factory=asyncio.Event, compare=False)

    async def renew(self) -> bool:
        return await renew_claim(
            idempotency_key=self.idempotency_key,
            claim_token=self.claim_token,
            namespace=self.namespace,
        )

    async def release(self) -> bool:
        return await release_unfinished_claim(
            idempotency_key=self.idempotency_key, claim_token=self.claim_token
        )

    async def ensure_held(self) -> None:
        """Return only while this worker owns the command; call before a side effect.

        Otherwise it signals the loss and waits: ``run_while_claimed`` cancels the caller.
        """
        row = await claim_still_owned(
            idempotency_key=self.idempotency_key, claim_token=self.claim_token
        )
        if row is None:
            self.lost.set()
            await asyncio.Event().wait()


def _stale_after_s() -> float:
    settings = get_settings()
    return min(
        settings.processed_command_stale_claim_seconds,
        settings.outbox_stale_in_progress_seconds,
    )


async def _renew_until_lost(claim: HeldClaim, *, stale_after_s: float) -> None:
    """Return once the claim is gone, or would go stale before the next renewal."""
    interval = stale_after_s / _BEATS_PER_STALE_WINDOW
    clock = asyncio.get_running_loop().time
    renewed_at = clock()
    while True:
        with suppress(TimeoutError):
            await asyncio.wait_for(claim.lost.wait(), timeout=interval)
            return
        started = clock()
        try:
            async with asyncio.timeout(interval / 2):
                owned = await claim.renew()
        except Exception as exc:
            logger.warning("Could not renew claim %s: %r", claim.idempotency_key, exc)
            owned = clock() - renewed_at + interval < stale_after_s
        else:
            renewed_at = started
        if not owned:
            return


async def _stop(task: asyncio.Future[Any]) -> None:
    if not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=_STOP_GRACE_S)
    if not task.done():
        logger.error("Step work did not stop within %.0fs of being cancelled", _STOP_GRACE_S)
    elif not task.cancelled():
        task.exception()  # mark as retrieved: the outcome is already decided


async def run_while_claimed(
    run: Callable[[], Awaitable[T]],
    *,
    claim: HeldClaim,
    timeout_s: float,
) -> T:
    """Return the work's result, renewing the claim until then.

    The work is cancelled when ``timeout_s`` passes (``ExecutionStepError`` with
    ``STEP_TIMEOUT``) or the claim is lost (``ClaimLostError``).
    """
    work = asyncio.ensure_future(run())
    heartbeat = asyncio.create_task(_renew_until_lost(claim, stale_after_s=_stale_after_s()))
    try:
        await asyncio.wait(
            {work, heartbeat}, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED
        )
        if work.done():
            return work.result()
        if heartbeat.done():
            raise ClaimLostError(claim.idempotency_key)
        message = f"Step did not finish within timeout_seconds={timeout_s:g}"
        raise ExecutionStepError(
            message,
            error_details={
                "code": STEP_TIMEOUT,
                "message": message,
                "timeout_seconds": timeout_s,
            },
        )
    finally:
        await _stop(work)
        await _stop(heartbeat)
