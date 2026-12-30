"""Stop a consumer process on SIGTERM or SIGINT without stranding its work."""

from __future__ import annotations

import asyncio
import logging
import signal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from common.messaging.protocols import MessageQueueConsumer

logger = logging.getLogger(__name__)


def stop_on_signals(shutdown: asyncio.Event, consumer: MessageQueueConsumer) -> None:
    """Set ``shutdown`` on the first signal; abort running handlers on the next."""

    def on_signal(signum: signal.Signals) -> None:
        if shutdown.is_set():
            logger.warning("%s again: stopping running work now", signum.name)
            consumer.abort()
            return
        logger.info("%s: taking no more work", signum.name)
        shutdown.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, on_signal, signum)


async def wait_for_any(event: asyncio.Event, *tasks: asyncio.Task[None]) -> None:
    """Return when ``event`` is set or one of ``tasks`` ends. The tasks keep running."""
    event_set = asyncio.create_task(event.wait())
    try:
        await asyncio.wait({event_set, *tasks}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        event_set.cancel()


async def drain_consumer(
    consumer: MessageQueueConsumer, consumer_task: asyncio.Task[None], *, grace_s: float
) -> None:
    """Let running handlers finish for ``grace_s``, then stop them; they hand their work back."""
    await consumer.stop()
    await asyncio.wait({consumer_task}, timeout=grace_s)
    if not consumer_task.done():
        logger.warning("Work still running after %.0fs is stopped and handed back", grace_s)
        consumer.abort()
    try:
        await consumer_task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Consumer failed")
