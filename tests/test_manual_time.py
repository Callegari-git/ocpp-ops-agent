"""ManualTime itself (src/ocpp_ops/virtual_time.py): sleeps wake in deadline order, one per
advance_to_next(), and nothing waits in real time."""

import asyncio
from contextlib import suppress
from datetime import timedelta

import pytest

from ocpp_ops.virtual_time import FakeClock, ManualTime


async def _run_until_parked() -> None:
    """Let the tasks just started reach their sleep (no I/O here: a few loop turns do)."""
    for _ in range(3):
        await asyncio.sleep(0)


def test_a_fake_clock_moves_only_when_told() -> None:
    clock = FakeClock()
    start = clock()
    assert clock() == start
    clock.advance(90)
    assert clock() == start + timedelta(seconds=90)


async def test_a_sleep_ends_when_time_is_advanced_to_it() -> None:
    time = ManualTime()
    start = time()
    task = asyncio.create_task(time.sleep(30))
    await _run_until_parked()
    assert not task.done()
    assert time.sleeper_count == 1
    assert time.next_deadline == start + timedelta(seconds=30)

    assert time.advance_to_next() == 30
    await task
    assert time() == start + timedelta(seconds=30)
    assert time.sleeper_count == 0
    assert time.next_deadline is None
    assert time.requested == [30]


async def test_sleeps_wake_in_deadline_order_and_ties_in_the_order_they_started() -> None:
    time = ManualTime()
    woken: list[str] = []

    async def sleeper(name: str, seconds: float) -> None:
        await time.sleep(seconds)
        woken.append(name)

    tasks = [
        asyncio.create_task(sleeper(name, seconds))
        for name, seconds in [("late", 20), ("first of two", 10), ("second of two", 10)]
    ]
    await _run_until_parked()

    # One sleeper per advance: the earliest, then the tie in FIFO order (no time passes).
    assert time.advance_to_next() == 10
    assert time.advance_to_next() == 0
    assert time.advance_to_next() == 10
    await asyncio.gather(*tasks)
    assert woken == ["first of two", "second of two", "late"]


async def test_a_cancelled_sleep_is_not_counted_and_never_woken() -> None:
    time = ManualTime()
    start = time()
    cancelled = asyncio.create_task(time.sleep(5))
    kept = asyncio.create_task(time.sleep(60))
    await _run_until_parked()
    assert time.sleeper_count == 2

    cancelled.cancel()
    with suppress(asyncio.CancelledError):
        await cancelled
    assert time.sleeper_count == 1
    assert time.next_deadline == start + timedelta(seconds=60)
    # Time goes straight to the sleep that is left, not to the cancelled one's deadline.
    assert time.advance_to_next() == 60
    await kept


async def test_advancing_with_nothing_asleep_is_an_error() -> None:
    with pytest.raises(AssertionError, match="nothing is sleeping"):
        ManualTime().advance_to_next()
