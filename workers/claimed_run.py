"""Run a step's work while its claim is held and its time has not run out."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from common.agent_adapter import ExecutionStepError
from common.config import get_settings
from common.error_codes import ErrorCode
from common.messaging.protocols import DeliveryLostError
from common.processed_command_claim import (
    call_already_sent,
    claim_still_owned,
    record_call_sent,
    release_unfinished_claim,
    renew_claim,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from uuid import UUID

logger = logging.getLogger(__name__)

T = TypeVar("T")

# How long stopped work may spend closing its connections before it is left behind.
_STOP_GRACE_S = 10.0
_BEATS_PER_STALE_WINDOW = 4


class ClaimLostError(DeliveryLostError):
    """Another worker may own the command now, so this one must not report a result."""


class StepClosedError(Exception):
    """The engine closed the step while this worker ran it, so there is nothing to report."""


@dataclass(frozen=True)
class HeldClaim:
    """The claim a worker took on one command."""

    step_span_id: str
    idempotency_key: str
    claim_token: UUID
    namespace: str
    lost: asyncio.Event = field(default_factory=asyncio.Event, compare=False)
    step_closed: asyncio.Event = field(default_factory=asyncio.Event, compare=False)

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

    async def permit_call(self, *, may_repeat: bool) -> None:
        """Return only if a tool call may be sent, with that recorded on the step.

        If the step is closed or the claim is gone, it signals that and waits:
        ``run_while_claimed`` cancels the caller.

        Raises:
            ExecutionStepError: The call must not be repeated, and a worker that had this
                command before may have sent it already (``CALL_OUTCOME_UNKNOWN``).
        """
        if await record_call_sent(
            step_span_id=self.step_span_id,
            idempotency_key=self.idempotency_key,
            claim_token=self.claim_token,
            may_repeat=may_repeat,
        ):
            return
        if await claim_still_owned(
            idempotency_key=self.idempotency_key, claim_token=self.claim_token
        ):
            if not may_repeat and await call_already_sent(
                step_span_id=self.step_span_id, idempotency_key=self.idempotency_key
            ):
                raise ExecutionStepError(
                    "The tool may have run, and was not called again: the worker that sent this "
                    "call stopped before it reported the result.",
                    code=ErrorCode.CALL_OUTCOME_UNKNOWN,
                )
            self.step_closed.set()
        self.lost.set()
        await asyncio.Event().wait()


def _stale_after_s() -> float:
    return get_settings().stale_after_seconds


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
    ``STEP_TIMEOUT``), the claim is lost (``ClaimLostError``), or the engine has closed the
    step (``StepClosedError``).
    """
    work = asyncio.ensure_future(run())
    heartbeat = asyncio.create_task(_renew_until_lost(claim, stale_after_s=_stale_after_s()))
    try:
        await asyncio.wait(
            {work, heartbeat}, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED
        )
        if work.done():
            return work.result()
        if claim.step_closed.is_set():
            raise StepClosedError(claim.idempotency_key)
        if heartbeat.done():
            raise ClaimLostError(claim.idempotency_key)
        raise ExecutionStepError(
            f"Step did not finish within timeout_seconds={timeout_s:g}",
            code=ErrorCode.STEP_TIMEOUT,
            error_details={"timeout_seconds": timeout_s},
        )
    finally:
        await _stop(work)
        await _stop(heartbeat)
