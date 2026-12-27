from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING

from common.config import get_settings
from common.db_startup import warn_if_pool_too_small
from common.plugins.messaging_wire import wire_messaging_from_registry
from common.plugins.registry import get_registry
from common.shutdown import drain_consumer, stop_on_signals, wait_for_any
from common.telemetry import configure_logging, setup_telemetry
from common.topics import TOPIC_ORCHESTRATOR_EVENTS

if TYPE_CHECKING:
    from collections.abc import Iterator

    from common.messaging.protocols import MessageQueueConsumer

logger = logging.getLogger(__name__)

# Together under 10s, the time Docker allows before it kills a container. An event is one short
# transaction, and one that is stopped is handed back.
_EVENT_GRACE_S = 5.0
_API_GRACE_S = 3


async def run_api_server(stop: asyncio.Event) -> None:
    """Run the FastAPI app in the same process as the consumer, until ``stop`` is set.

    Stopping it also closes the database connections, so the consumer must be done by then.
    """
    from uvicorn import Config, Server

    from engine.api.api import app, notify_api_listening

    class EngineServer(Server):
        """Signal listen readiness only after Uvicorn binds the HTTP socket."""

        @contextmanager
        def capture_signals(self) -> Iterator[None]:
            yield  # main() handles them

        async def startup(self, sockets=None) -> None:
            await super().startup(sockets=sockets)
            if self.started:
                notify_api_listening(self.config.host, self.config.port)

    s = get_settings()
    config = Config(
        app=app,
        host=s.engine_api_host,
        port=s.engine_api_port,
        timeout_graceful_shutdown=_API_GRACE_S,
    )
    server = EngineServer(config)

    async def exit_on_stop() -> None:
        await stop.wait()
        server.should_exit = True

    stopper = asyncio.create_task(exit_on_stop())
    try:
        await server.serve()
    finally:
        stopper.cancel()


async def main():
    """Main application entrypoint: API server + outbox consumer."""
    from common.plugins.loader import load_plugins_from_env

    load_plugins_from_env()
    wire_messaging_from_registry()

    setup_telemetry("engine-node")
    configure_logging("engine-node", level=get_settings().logging_level)

    from common.prompts import validate_prompts_root_if_configured

    validate_prompts_root_if_configured()
    logger.info("Starting Engine...")

    from engine.api.api import api_listening
    from engine.logic import process_saga_event

    settings = get_settings()
    consumer = get_registry().messaging.create_consumer(
        topic=TOPIC_ORCHESTRATOR_EVENTS,
        group_id="engine_consumer_group",
        handler=process_saga_event,
        max_in_flight=settings.engine_max_in_flight,
    )
    shutdown = asyncio.Event()
    stop_on_signals(shutdown, consumer)

    stop_api = asyncio.Event()
    api_task = asyncio.create_task(run_api_server(stop_api))
    listening = asyncio.create_task(_wait_until_set(api_listening))
    try:
        await wait_for_any(shutdown, api_task, listening)
        if api_listening.is_set() and not shutdown.is_set():
            warn_if_pool_too_small(
                db_url=settings.db_url,
                max_in_flight=settings.engine_max_in_flight,
                setting="ENGINE_MAX_IN_FLIGHT",
            )
            await _consume_until_stopped(consumer, shutdown=shutdown, api_task=api_task)
    finally:
        listening.cancel()
        stop_api.set()
        try:
            await api_task
        except Exception:
            logger.exception("Engine API failed")
        logger.info("Engine shut down.")


async def _wait_until_set(event: asyncio.Event) -> None:
    await event.wait()


async def _consume_until_stopped(
    consumer: MessageQueueConsumer, *, shutdown: asyncio.Event, api_task: asyncio.Task[None]
) -> None:
    from common.outbox_reap_loop import run_outbox_reap_loop

    consumer_task = asyncio.create_task(consumer.start())
    reap_task = asyncio.create_task(run_outbox_reap_loop(shutdown, engine_only=True))
    try:
        await wait_for_any(shutdown, consumer_task, api_task)
    finally:
        shutdown.set()
        reap_task.cancel()
        await asyncio.gather(reap_task, return_exceptions=True)
        await drain_consumer(consumer, consumer_task, grace_s=_EVENT_GRACE_S)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("\nShutting down Engine...")
