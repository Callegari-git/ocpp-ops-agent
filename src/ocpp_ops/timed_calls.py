"""Waiting for an answer on the injected clock, not on ocpp's real-time timer.

ocpp's ChargePoint.call() waits for the answer with asyncio.wait_for(response_timeout)
(ocpp 2.1.0, charge_point.py, _get_specific_response): a real-time timer. Under a virtual
clock it would fire whenever the machine gets there, so the same seed could give another
run (CLAUDE.md: every wait goes through the injected sleep). Both sides of our OCPP link,
the charger and the CSMS, wait through timed_call() instead.
"""

import asyncio
from collections.abc import Awaitable
from contextlib import suppress
from typing import Any

from ocpp.v16 import ChargePoint

from ocpp_ops.clock import Sleep
from ocpp_ops.message_log import Connection, parse_frame

# ocpp's own timer, set where it never fires first (ten years). Not None: ocpp computes
# with it when an answer with an unknown id arrives.
OCPP_TIMEOUT_OUT_OF_THE_WAY_S = 10 * 365 * 24 * 3600


class TimedCallsChargePoint(ChargePoint):
    def __init__(
        self, charge_point_id: str, connection: Connection, sleep: Sleep, answer_timeout: float
    ) -> None:
        super().__init__(
            charge_point_id, connection, response_timeout=OCPP_TIMEOUT_OUT_OF_THE_WAY_S
        )
        self._sleep = sleep
        self.answer_timeout = answer_timeout
        # Set once the CALL in flight has actually been sent (see _send).
        self._call_sent: asyncio.Event | None = None

    async def _send(self, message: str) -> None:
        """ocpp sends every frame through here: our CALLs and our answers to the peer's.
        Callers hold a lock, so one CALL at most is in flight: any CALL is that one."""
        await super()._send(message)
        if self._call_sent is not None and parse_frame(message).message_type == "CALL":
            self._call_sent.set()

    async def timed_call(self, request: Any, **kwargs: Any) -> Any:
        """call(request, suppress=False), but the wait for the answer, and only that wait,
        is a sleep of `answer_timeout` on the injected clock. As with ocpp's own timer, a
        CALL held on its way out (charger/frames.py) is not timed: it has not left.

        Raises TimeoutError, like ocpp did. The ocpp call runs in a task of its own, which
        is cancelled on timeout: that releases ocpp's lock, and a late answer is ignored
        (ocpp logs "unknown unique id"). Callers serialize their calls (one at a time).
        """
        sent = self._call_sent = asyncio.Event()
        call = asyncio.ensure_future(self.call(request, suppress=False, **kwargs))
        try:
            await _first(call, sent.wait())
            if not call.done():
                await _first(call, self._sleep(self.answer_timeout))
            if not call.done():
                action = type(request).__name__
                raise TimeoutError(f"no answer to {action} within {self.answer_timeout} s")
            return call.result()
        finally:
            self._call_sent = None
            if not call.done():
                call.cancel()
                # On Python 3.11 the cancelled call may swallow its cancellation and return
                # a late answer (gh-86296): it is ignored either way.
                with suppress(asyncio.CancelledError):
                    await call


async def _first(task: "asyncio.Future[Any]", other: Awaitable[Any]) -> None:
    """Wait until `task` is done or `other` completes, whichever comes first."""
    waiter = asyncio.ensure_future(other)
    try:
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
