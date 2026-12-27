from __future__ import annotations

import asyncio
import logging
import signal
from typing import TYPE_CHECKING

from common.config import get_settings
from common.db_startup import warn_if_pool_too_small
from common.outbox_reap_loop import run_outbox_reap_loop
from common.plugins.messaging_wire import wire_messaging_from_registry
from common.plugins.registry import get_registry
from common.telemetry import configure_logging, setup_telemetry
from common.topics import TOPIC_WORKER_COMMANDS
from workers.claim_reap import run_claim_reap_loop
from workers.db import init_db
from workers.gateway.server import agent_gateway
from workers.logic import handle_worker_command

if TYPE_CHECKING:
    from common.messaging.protocols import MessageQueueConsumer

logger = logging.getLogger(__name__)


async def _await_shutdown_task(task: asyncio.Task[None]) -> None:
    """Drain a background task during shutdown without aborting worker teardown."""
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.debug("Background task already exited during shutdown", exc_info=True)


def _on_stop_signal(
    signum: signal.Signals, shutdown: asyncio.Event, consumer: MessageQueueConsumer
) -> None:
    if shutdown.is_set():
        logger.warning("%s again: stopping running steps now", signum.name)
        consumer.abort()
        return
    logger.info("%s: taking no more steps", signum.name)
    shutdown.set()


async def _until_stopped(consumer_task: asyncio.Task[None], shutdown: asyncio.Event) -> None:
    """Wait for a reason to shut down: a signal, a crashed reaper, or a crashed consumer."""
    stop_requested = asyncio.create_task(shutdown.wait())
    try:
        await asyncio.wait({consumer_task, stop_requested}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop_requested.cancel()


async def _drain(
    consumer: MessageQueueConsumer, consumer_task: asyncio.Task[None], *, grace_s: float
) -> None:
    """Let running steps finish for ``grace_s``, then stop them and hand them back."""
    await consumer.stop()
    await asyncio.wait({consumer_task}, timeout=grace_s)
    if not consumer_task.done():
        logger.warning("Steps still running after %.0fs are stopped and handed back", grace_s)
        consumer.abort()
    try:
        await consumer_task
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("Consumer failed")


async def main():
    """Main application entrypoint for the Worker."""
    setup_telemetry("worker-node")
    configure_logging("worker-node", level=get_settings().logging_level)

    from common.plugins.loader import load_plugins_from_env

    load_plugins_from_env()
    wire_messaging_from_registry()

    logger.info("Starting Worker service...")

    await init_db()
    logger.info("Worker database connection established.")

    settings = get_settings()
    warn_if_pool_too_small(
        db_url=settings.db_url,
        max_in_flight=settings.worker_max_in_flight,
        setting="WORKER_MAX_IN_FLIGHT",
    )
    if settings.gateway_url:
        await agent_gateway.start(
            url=settings.gateway_url, host=settings.gateway_host, port=settings.gateway_port
        )
    consumer = get_registry().messaging.create_consumer(
        topic=TOPIC_WORKER_COMMANDS,
        group_id="workers_consumer_group",
        handler=handle_worker_command,
        max_in_flight=settings.worker_max_in_flight,
    )
    shutdown = asyncio.Event()
    consumer_task = asyncio.create_task(consumer.start())
    reap_task = asyncio.create_task(run_claim_reap_loop(shutdown))
    outbox_reap_task = asyncio.create_task(run_outbox_reap_loop(shutdown, engine_only=False))

    def handle_reaper_exit(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        try:
            task.result()
        except Exception as e:
            logger.critical("Background worker task crashed unexpectedly: %s", e)
            shutdown.set()

    reap_task.add_done_callback(handle_reaper_exit)
    outbox_reap_task.add_done_callback(handle_reaper_exit)

    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(
            signum, _on_stop_signal, signum, shutdown, consumer
        )
    grace_s = settings.worker_shutdown_grace_seconds
    try:
        await _until_stopped(consumer_task, shutdown)
    except asyncio.CancelledError:
        grace_s = 0.0
    finally:
        shutdown.set()
        reap_task.cancel()
        outbox_reap_task.cancel()
        await _await_shutdown_task(reap_task)
        await _await_shutdown_task(outbox_reap_task)
        await _drain(consumer, consumer_task, grace_s=grace_s)
        await agent_gateway.stop()  # last: steps still draining may need it
        logger.info("Worker shut down.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("\nShutting down Worker...")
