"""Postgres outbox consumer: claims are bounded by free handler slots; optional per-saga FIFO.

A consumer must only flip a row to ``IN_PROGRESS`` when it can start handling it. Claiming
ahead of capacity hides work from other replicas and, after a crash, strands those rows
``IN_PROGRESS`` until outbox reap. With ``per_saga_fifo`` (engine topic), rows of one saga are
handled strictly one at a time in ``created_at`` order while different sagas run in parallel.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import defaultdict
from typing import Any

import pytest
from common.messaging.postgres import PostgresQueueConsumer
from common.models import OutboxEvent, OutboxStatus

pytestmark = pytest.mark.postgres

TOPIC = "test-consumer-capacity"


async def _seed(count: int, *, saga: str = "a", topic: str = TOPIC, status=OutboxStatus.PENDING):
    rows = []
    for i in range(count):
        rows.append(
            await OutboxEvent.create(
                namespace="default",
                saga_trace_id=saga * 32,
                step_span_id="b" * 16,
                event_type="EVT",
                destination_topic=topic,
                payload={"saga": saga, "seq": i},
                status=status,
            )
        )
    return rows


async def _count(status: OutboxStatus, topic: str = TOPIC) -> int:
    return await OutboxEvent.filter(destination_topic=topic, status=status).count()


class _Probe:
    """Handler that records concurrency; optionally blocks until ``gate`` is set."""

    def __init__(self, *, block: bool = False, delay: float | dict[str, float] = 0.0) -> None:
        self.gate = asyncio.Event()
        if not block:
            self.gate.set()
        self.delay = delay
        self.active = 0
        self.peak = 0
        self.active_by_saga: dict[str, int] = defaultdict(int)
        self.peak_by_saga: dict[str, int] = defaultdict(int)
        self.order_by_saga: dict[str, list[int]] = defaultdict(list)
        self.started = 0
        self.done = 0

    def handler(self) -> Any:
        async def handle(payload: dict) -> None:
            saga = payload["saga"]
            self.started += 1
            self.active += 1
            self.active_by_saga[saga] += 1
            self.peak = max(self.peak, self.active)
            self.peak_by_saga[saga] = max(self.peak_by_saga[saga], self.active_by_saga[saga])
            self.order_by_saga[saga].append(payload["seq"])
            try:
                await self.gate.wait()
                delay = self.delay.get(saga, 0.0) if isinstance(self.delay, dict) else self.delay
                if delay:
                    await asyncio.sleep(delay)
            finally:
                self.active -= 1
                self.active_by_saga[saga] -= 1
                self.done += 1

        return handle


def _consumer(handler, **kwargs) -> PostgresQueueConsumer:
    opts: dict[str, Any] = {"poll_interval": 0.05, "wake_enabled": False, "topic": TOPIC}
    opts.update(kwargs)
    return PostgresQueueConsumer(group_id="g", handler=handler, **opts)


async def _wait_until(predicate, *, within: float = 10.0) -> None:
    async with asyncio.timeout(within):
        while not await predicate():  # noqa: ASYNC110 — polls DB state, no in-process event
            await asyncio.sleep(0.02)


@contextlib.asynccontextmanager
async def _running(*consumers: PostgresQueueConsumer):
    tasks = [asyncio.create_task(c.start()) for c in consumers]
    try:
        yield
    finally:
        for c in consumers:
            await c.stop()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)


# --- bounded claiming --------------------------------------------------------------------


async def test_claims_never_exceed_free_capacity():
    await _seed(20)
    probe = _Probe(block=True)
    consumer = _consumer(probe.handler(), max_in_flight=3)

    async with _running(consumer):

        async def three_started() -> bool:
            return probe.started == 3

        await _wait_until(three_started)
        await asyncio.sleep(0.3)  # several poll intervals: a greedy consumer would claim more
        assert await _count(OutboxStatus.IN_PROGRESS) == 3
        assert await _count(OutboxStatus.PENDING) == 17

        probe.gate.set()

        async def all_done() -> bool:
            return await _count(OutboxStatus.COMPLETED) == 20

        await _wait_until(all_done)

    assert probe.peak == 3


async def test_batch_size_caps_a_single_claim():
    await _seed(10)
    consumer = _consumer(_Probe(block=True).handler(), max_in_flight=8, batch_size=3)
    assert await consumer._poll_and_dispatch() == 3
    assert await _count(OutboxStatus.IN_PROGRESS) == 3
    for task in consumer._in_flight:
        task.cancel()
    await asyncio.gather(*consumer._in_flight, return_exceptions=True)


async def test_full_consumer_does_not_claim():
    await _seed(3)
    probe = _Probe(block=True)
    consumer = _consumer(probe.handler(), max_in_flight=1)
    assert await consumer._poll_and_dispatch() == 1
    assert await consumer._poll_and_dispatch() == 0  # no free slot: nothing claimed
    assert await _count(OutboxStatus.PENDING) == 2
    probe.gate.set()
    await consumer._drain_in_flight()


async def test_freed_slot_is_refilled_without_waiting_for_the_poll_interval():
    """A finished handler wakes the loop: the next row starts right away, not after a poll."""
    await _seed(3)
    probe = _Probe()
    consumer = _consumer(probe.handler(), max_in_flight=1, poll_interval=30.0)

    t0 = time.perf_counter()
    async with _running(consumer):

        async def all_done() -> bool:
            return await _count(OutboxStatus.COMPLETED) == 3

        await _wait_until(all_done, within=5.0)
    assert time.perf_counter() - t0 < 5.0


async def test_replicas_share_the_backlog():
    """With one replica busy, the other picks up the remaining rows (nothing hoarded)."""
    await _seed(6)
    probe = _Probe(block=True)
    first = _consumer(probe.handler(), max_in_flight=2)
    second = _consumer(probe.handler(), max_in_flight=2)

    async with _running(first, second):

        async def four_started() -> bool:
            return probe.started == 4

        await _wait_until(four_started)
        assert len(first._in_flight) == 2
        assert len(second._in_flight) == 2
        assert await _count(OutboxStatus.PENDING) == 2
        probe.gate.set()

        async def all_done() -> bool:
            return await _count(OutboxStatus.COMPLETED) == 6

        await _wait_until(all_done)


async def test_stop_leaves_the_unclaimed_backlog_pending():
    await _seed(10)
    probe = _Probe(block=True)
    consumer = _consumer(probe.handler(), max_in_flight=2)
    task = asyncio.create_task(consumer.start())

    async def two_started() -> bool:
        return probe.started == 2

    await _wait_until(two_started)
    await consumer.stop()
    probe.gate.set()  # let the two in-flight handlers finish (drain)
    await asyncio.wait_for(task, timeout=10.0)

    assert await _count(OutboxStatus.COMPLETED) == 2
    assert await _count(OutboxStatus.PENDING) == 8
    assert await _count(OutboxStatus.IN_PROGRESS) == 0


async def test_rows_claimed_as_shutdown_begins_are_released():
    await _seed(2)
    probe = _Probe()
    consumer = _consumer(probe.handler(), max_in_flight=2)
    consumer._shutdown.set()
    assert await consumer._poll_and_dispatch() == 0
    assert await _count(OutboxStatus.PENDING) == 2
    assert probe.started == 0


# --- per-saga FIFO -----------------------------------------------------------------------


async def _seed_interleaved(sagas: str, per_saga: int) -> None:
    for i in range(per_saga):
        for saga in sagas:
            await OutboxEvent.create(
                namespace="default",
                saga_trace_id=saga * 32,
                step_span_id="b" * 16,
                event_type="EVT",
                destination_topic=TOPIC,
                payload={"saga": saga, "seq": i},
                status=OutboxStatus.PENDING,
            )


@pytest.mark.parametrize("replicas", [1, 2])
async def test_per_saga_fifo_orders_each_saga_and_runs_sagas_in_parallel(replicas):
    await _seed_interleaved("abcd", per_saga=4)
    # Saga "a" is slow: a consumer without per-saga ordering would start a's next row while
    # the previous one is still running.
    probe = _Probe(delay={"a": 0.15, "b": 0.01, "c": 0.01, "d": 0.01})
    consumers = [
        _consumer(probe.handler(), max_in_flight=4, per_saga_fifo=True) for _ in range(replicas)
    ]

    async with _running(*consumers):

        async def all_done() -> bool:
            return await _count(OutboxStatus.COMPLETED) == 16

        await _wait_until(all_done)

    assert dict(probe.peak_by_saga) == dict.fromkeys("abcd", 1)  # never two of one saga at once
    assert all(order == [0, 1, 2, 3] for order in probe.order_by_saga.values())
    assert probe.peak > 1  # different sagas did run concurrently


async def test_without_per_saga_fifo_rows_of_one_saga_run_concurrently():
    """Worker-commands semantics (default): no per-saga ordering constraint."""
    await _seed(4, saga="a")
    probe = _Probe(block=True)
    consumer = _consumer(probe.handler(), max_in_flight=4)
    assert await consumer._poll_and_dispatch() == 4
    await asyncio.sleep(0.05)
    assert probe.peak_by_saga["a"] == 4
    probe.gate.set()
    await consumer._drain_in_flight()


async def test_per_saga_fifo_claim_takes_one_row_per_saga():
    await _seed_interleaved("ab", per_saga=3)
    consumer = _consumer(_Probe(block=True).handler(), max_in_flight=6, per_saga_fifo=True)
    assert await consumer._poll_and_dispatch() == 2
    claimed = await OutboxEvent.filter(destination_topic=TOPIC, status=OutboxStatus.IN_PROGRESS)
    assert sorted((r.payload["saga"], r.payload["seq"]) for r in claimed) == [("a", 0), ("b", 0)]
    for task in consumer._in_flight:
        task.cancel()
    await asyncio.gather(*consumer._in_flight, return_exceptions=True)


async def test_per_saga_fifo_stuck_row_blocks_only_its_own_saga():
    """An earlier IN_PROGRESS row (e.g. crashed consumer, awaiting reap) holds back later rows of
    that saga only; a FAILED earlier row does not block anything."""
    await _seed(1, saga="a", status=OutboxStatus.IN_PROGRESS)
    await _seed(1, saga="b", status=OutboxStatus.FAILED)
    await _seed_interleaved("ab", per_saga=1)
    consumer = _consumer(_Probe().handler(), max_in_flight=4, per_saga_fifo=True)

    assert await consumer._poll_and_dispatch() == 1
    await consumer._drain_in_flight()
    done = await OutboxEvent.filter(destination_topic=TOPIC, status=OutboxStatus.COMPLETED)
    assert [r.payload["saga"] for r in done] == ["b"]
    assert (
        await OutboxEvent.filter(
            destination_topic=TOPIC, status=OutboxStatus.PENDING, saga_trace_id="a" * 32
        ).count()
        == 1
    )
