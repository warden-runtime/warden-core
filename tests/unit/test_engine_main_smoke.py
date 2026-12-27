"""Smoke tests for engine.main daemon wiring and teardown."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from engine.api.api import api_listening
from engine.main import main


@pytest.fixture(autouse=True)
def _reset_api_listening():
    api_listening.clear()
    yield
    api_listening.clear()


async def _wait_outbox_reap(shutdown: asyncio.Event, **kwargs: object) -> None:
    await shutdown.wait()


@pytest.fixture
def engine_boot_mocks(mocker):
    mocker.patch("common.plugins.loader.load_plugins_from_env")
    mocker.patch("engine.main.wire_messaging_from_registry")
    mocker.patch("engine.main.setup_telemetry")
    mocker.patch("engine.main.configure_logging")
    mocker.patch("common.prompts.validate_prompts_root_if_configured")

    async def _fake_api(stop: asyncio.Event) -> None:
        from engine.api.api import notify_api_listening

        notify_api_listening("127.0.0.1", 8000)
        await stop.wait()

    mocker.patch("engine.main.run_api_server", side_effect=_fake_api)

    mock_consumer = mocker.MagicMock()

    stopped = asyncio.Event()

    async def _block_consumer() -> None:
        await stopped.wait()

    mock_consumer.start = AsyncMock(side_effect=_block_consumer)
    mock_consumer.stop = AsyncMock(side_effect=stopped.set)
    registry = mocker.patch("engine.main.get_registry").return_value
    registry.messaging.create_consumer.return_value = mock_consumer
    mock_consumer.registry = registry

    mock_reap = mocker.patch(
        "common.outbox_reap_loop.run_outbox_reap_loop",
        new_callable=AsyncMock,
        side_effect=_wait_outbox_reap,
    )
    return mock_consumer, mock_reap


@pytest.mark.asyncio
async def test_engine_main_wires_consumer_and_reap_after_api_listen(engine_boot_mocks, monkeypatch):
    from common.config import get_settings

    monkeypatch.setattr(get_settings(), "engine_max_in_flight", 7)
    mock_consumer, mock_reap = engine_boot_mocks
    task = asyncio.create_task(main())
    await asyncio.wait_for(api_listening.wait(), timeout=2.0)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    mock_consumer.start.assert_awaited()
    mock_reap.assert_awaited_once()
    mock_consumer.stop.assert_awaited()
    # the engine consumer runs ENGINE_MAX_IN_FLIGHT events concurrently
    create_consumer = mock_consumer.registry.messaging.create_consumer
    assert create_consumer.call_args.kwargs["max_in_flight"] == 7


@pytest.mark.asyncio
async def test_engine_exits_when_the_api_cannot_start(engine_boot_mocks, mocker):
    async def _fails_to_start(_stop: asyncio.Event) -> None:
        return

    mocker.patch("engine.main.run_api_server", side_effect=_fails_to_start)
    mock_consumer, _ = engine_boot_mocks
    await asyncio.wait_for(main(), timeout=2.0)
    mock_consumer.start.assert_not_awaited()
