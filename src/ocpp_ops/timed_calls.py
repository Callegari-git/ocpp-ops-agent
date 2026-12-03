"""Waiting for an answer on the injected clock, not on ocpp's real-time timer.

ocpp's ChargePoint.call() waits for the answer with asyncio.wait_for(response_timeout)
(ocpp 2.1.0, charge_point.py, _get_specific_response): a real-time timer. Under a virtual
clock it would fire whenever the machine gets there, so the same seed could give another
run (CLAUDE.md: every wait goes through the injected sleep). Both sides of our OCPP link,
the charger and the CSMS, wait through timed_call() instead.
"""

import asyncio
import random
import uuid
from collections.abc import Awaitable
from typing import Any

from ocpp.v16 import ChargePoint
from websockets.exceptions import ConnectionClosedError

from ocpp_ops.cancellation import is_cancelling
from ocpp_ops.clock import Sleep
from ocpp_ops.message_log import Connection, parse_frame

# ocpp's own timer, set where it never fires first (ten years). Not None: ocpp computes
# with it when an answer with an unknown id arrives.
OCPP_TIMEOUT_OUT_OF_THE_WAY_S = 10 * 365 * 24 * 3600


def seeded_message_id(rng: random.Random) -> str:
    """A uuid4-shaped message id drawn from a seeded RNG: the same seed gives the same ids,
    so the same run (CLAUDE.md: reproducibility). Used by both sides of the link."""
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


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
        # Set when the session is over (close_calls): no answer can arrive any more.
        self._closed = asyncio.Event()
        # The id of the CALL in flight, and whether its answer has been received (see
        # route_message): an answered call is never aborted by close_calls.
        self._pending_id: str | None = None
        self._answered = False

    def close_calls(self) -> None:
        """The session is over (its receive loop has ended): a call still waiting for its
        answer fails now with ConnectionClosed instead of waiting out its timeout, and a
        later call on this ChargePoint (e.g. a task that captured it) fails at once."""
        self._closed.set()

    async def route_message(self, raw_msg: str | bytes) -> None:
        """Every frame received goes through here (ocpp's receive loop)."""
        frame = parse_frame(raw_msg)
        if frame.message_type in ("CALLRESULT", "CALLERROR") and (
            frame.message_id is not None and frame.message_id == self._pending_id
        ):
            self._answered = True
        await super().route_message(raw_msg)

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

        Raises TimeoutError, like ocpp did, or ConnectionClosed once the session is over
        (close_calls). The ocpp call runs in a task of its own, which is cancelled on
        timeout: that releases ocpp's lock, and a late answer is ignored (ocpp logs
        "unknown unique id"). Callers serialize their calls (one at a time).
        """
        if self._closed.is_set():
            raise ConnectionClosedError(None, None)
        # Our own id (ocpp would make a uuid4 too): we must know it to see its answer.
        unique_id = kwargs.pop("unique_id", None) or str(uuid.uuid4())
        self._pending_id, self._answered = unique_id, False
        sent = self._call_sent = asyncio.Event()
        call = asyncio.ensure_future(
            self.call(request, suppress=False, unique_id=unique_id, **kwargs)
        )
        try:
            await _first(call, sent.wait(), self._closed.wait())
            if not call.done() and not self._closed.is_set():
                await _first(call, self._sleep(self.answer_timeout), self._closed.wait())
            if not call.done() and self._closed.is_set():
                if not self._answered:
                    raise ConnectionClosedError(None, None)
                # Answered before the close: ocpp is still reading the answer (it validates
                # it in a thread). It is ours.
                await call
            if not call.done():
                action = type(request).__name__
                raise TimeoutError(f"no answer to {action} within {self.answer_timeout} s")
            return call.result()
        finally:
            self._call_sent = None
            self._pending_id = None
            if not call.done():
                call.cancel()
                try:
                    await call
                except asyncio.CancelledError:
                    # Expected from the call we cancelled. But if *our* task is being
                    # cancelled meanwhile, that cancellation must go on, not be swallowed.
                    if is_cancelling():
                        raise
                except Exception:  # noqa: S110
                    # It failed on its way out (e.g. the connection closed): the caller
                    # already has its outcome. On Python 3.11 the cancelled call may also
                    # return a late answer (gh-86296): ignored either way.
                    pass
            elif not call.cancelled():
                # Done, maybe failed while we were being cancelled (we then never read its
                # result): retrieve its exception, or asyncio logs "Task exception was never
                # retrieved". Whatever it is, the caller already has its own outcome.
                call.exception()


async def _first(task: "asyncio.Future[Any]", *others: Awaitable[Any]) -> None:
    """Wait until `task` is done or one of `others` completes, whichever comes first."""
    waiters = [asyncio.ensure_future(other) for other in others]
    try:
        await asyncio.wait({task, *waiters}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()
