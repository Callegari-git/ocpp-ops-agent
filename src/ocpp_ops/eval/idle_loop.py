"""Who moves virtual time in a whole run: nobody, until the event loop is idle and nothing
is in flight.

ManualTime (virtual_time.py) only moves when somebody advances it. In a test, the test does,
after waiting for the effect of each step. In a whole run (a fleet, its drivers, faults, the
detector, an agent), nobody can list those effects by hand. This module finds the moment
generically, with two facts:

1. asyncio asks its selector to *wait* (`select(timeout)` with a timeout that is not 0) only
   when no task can run right now. So inside that call, every task is parked: asleep on
   the clock, or waiting for something from outside the loop (a frame on a socket, a
   thread, a model's reply).
2. What comes from outside is known: each party says whether it is at rest (eval/rest.py:
   no CALL waiting for its answer, no connection half open, no model request out).

Idle and at rest: nothing more can happen at this instant of virtual time, whatever the
machine's speed. Then, and only then, time moves to the next sleep's deadline and wakes that
one sleeper. A run is therefore the same on a fast and on a slow machine.
"""

import asyncio
import selectors
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from time import perf_counter
from typing import Any, TypeVar

from ocpp_ops.virtual_time import ManualTime

# While the run is not at rest, look again at least this often (real seconds), even if
# nothing arrives: it is how a run that stopped moving gets noticed.
LOOK_AGAIN_S = 0.5


T = TypeVar("T")


class StuckError(RuntimeError):
    """The run is idle but not at rest, and nothing has arrived for too long: something
    is waited for that will never come. The message says who is not at rest."""


class _IdleSelector(selectors.DefaultSelector):
    """The platform's selector, which first asks `on_idle()` each time the loop is about
    to wait. If that made something runnable (it woke a sleeper), no waiting."""

    def __init__(self, on_idle: Callable[[], bool]) -> None:
        super().__init__()
        self._on_idle = on_idle

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        # asyncio passes 0 when a task or a timer is ready to run (BaseEventLoop._run_once):
        # then the loop is not idle, and this is a plain poll of the sockets.
        if timeout is None or timeout > 0:
            if self._on_idle():
                timeout = 0
            else:
                timeout = LOOK_AGAIN_S if timeout is None else min(timeout, LOOK_AGAIN_S)
        return super().select(timeout)


class VirtualRun:
    """Drives one ManualTime for one event loop.

    Use: build the loop with new_event_loop(), say with watch() how to tell that the run
    is at rest, then `await run_until(moment)`: virtual time passes, one sleep at a time.
    Outside run_until() time stands still (setting a run up, stopping it).
    """

    def __init__(self, time: ManualTime, stuck_after_s: float = 30.0) -> None:
        """`stuck_after_s`: real seconds idle and not at rest before run_until() fails with
        StuckError. Waiting for something outside the simulation (a model) has no limit."""
        self.time = time
        self._stuck_after_s = stuck_after_s
        self._at_rest: Callable[[], bool] = lambda: True
        self._explain: Callable[[], str] = lambda: ""
        self._waiting_outside: Callable[[], bool] = lambda: False
        self._until: datetime | None = None
        self._reached: asyncio.Future[None] | None = None
        self._not_at_rest_since: float | None = None
        self.advances = 0  # sleeps woken, for measurements

    def new_event_loop(self) -> asyncio.AbstractEventLoop:
        """For asyncio.Runner(loop_factory=...): a selector event loop that asks this run
        before it waits."""
        return asyncio.SelectorEventLoop(_IdleSelector(self._on_idle))

    def watch(
        self,
        at_rest: Callable[[], bool],
        explain: Callable[[], str],
        waiting_outside: Callable[[], bool] = lambda: False,
    ) -> None:
        """`at_rest()`: nothing is in flight (called only while the loop is idle).
        `explain()`: who is not at rest, for StuckError. `waiting_outside()`: the run
        waits for something outside the simulation, for as long as it takes."""
        self._at_rest, self._explain, self._waiting_outside = at_rest, explain, waiting_outside

    async def run_until(self, moment: datetime) -> None:
        """Let virtual time pass until `moment`: every sleep due by then is woken, in
        deadline order, each one only once the run is at rest again."""
        self._reached = asyncio.get_running_loop().create_future()
        self._until = moment
        try:
            await self._reached
        finally:
            self._until = self._reached = self._not_at_rest_since = None

    async def run_for(self, seconds: float) -> None:
        await self.run_until(self.time() + timedelta(seconds=seconds))

    def _on_idle(self) -> bool:
        """Called by the selector when no task can run. True if it made one runnable."""
        reached, until = self._reached, self._until
        if reached is None or until is None or reached.done():
            return False  # nobody asked for time to pass
        if not self._at_rest():
            return self._still_waiting(reached)
        self._not_at_rest_since = None
        deadline = self.time.next_deadline
        if deadline is None or deadline > until:
            # Nothing is due before `until`: safe to jump there, and the run is done.
            self.time.current = max(self.time.current, until)
            reached.set_result(None)
        else:
            self.time.advance_to_next()
            self.advances += 1
        return True

    def _still_waiting(self, reached: "asyncio.Future[None]") -> bool:
        """Idle, not at rest: something real is on its way (a frame, a thread, a reply).
        Wait for it in real time; fail if it has been too long."""
        now = perf_counter()
        # Waiting outside (a model request, with its retries): the count starts again each
        # time we look, so it can never run out. That wait's only bound is its own client's
        # timeout. The limit applies again from the moment the reply is in.
        if self._waiting_outside() or self._not_at_rest_since is None:
            self._not_at_rest_since = now
            return False
        waited = now - self._not_at_rest_since
        if waited < self._stuck_after_s:
            return False
        reached.set_exception(
            StuckError(
                f"virtual time {self.time().isoformat()}: idle and not at rest for "
                f"{waited:.1f} s of real time.\n{self._explain()}"
            )
        )
        return True


def run_virtual(
    main: Callable[[VirtualRun], Coroutine[Any, Any, T]], stuck_after_s: float = 30.0
) -> T:
    """Run `main(run)` to its end in an event loop of its own, on a new virtual clock.
    Like asyncio.run(), for a run on virtual time."""
    run = VirtualRun(ManualTime(), stuck_after_s)
    with asyncio.Runner(loop_factory=run.new_event_loop) as runner:
        return runner.run(main(run))
