"""The connection seam: where a charger's frames can be dropped, delayed or held.

It sits between the charger's ChargePoint and its websocket, and asks the charger's hooks
about every frame (charger/hooks.py). It knows nothing about faults. A hook that waits
delays the frame; one that never returns holds it. An outgoing CALL held here never times
out: ocpp only times the wait for the answer, not the send. That is how a charger goes
silent while its socket stays open.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from websockets.exceptions import ConnectionClosedError

from ocpp_ops.charger.hooks import ChargerHooks
from ocpp_ops.message_log import Connection, Direction, parse_frame

if TYPE_CHECKING:  # only for type hints; avoids a circular import at runtime
    from ocpp_ops.charger.charger import VirtualCharger


class FrameSeam:
    """A Connection that lets the hooks decide each frame's fate."""

    def __init__(self, connection: Connection, charger: VirtualCharger, hooks: ChargerHooks):
        self._connection = connection
        self._charger = charger
        self._hooks = hooks
        self._closed = asyncio.Event()

    async def recv(self) -> str | bytes:
        while True:
            raw = await self._connection.recv()
            if await self._allowed("in", raw):
                return raw  # a dropped one is as if it never arrived

    async def send(self, message: str) -> None:
        if await self._allowed("out", message):
            await self._connection.send(message)

    def close(self) -> None:
        """The session is over: frames still held are released with ConnectionClosed, so
        whoever sent them (a driver's task, not only session tasks) does not wait forever."""
        self._closed.set()

    async def _allowed(self, direction: Direction, raw: str | bytes) -> bool:
        decision = asyncio.ensure_future(
            self._hooks.frame(self._charger, direction, parse_frame(raw))
        )
        closed = asyncio.ensure_future(self._closed.wait())
        try:
            await asyncio.wait({decision, closed}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            closed.cancel()
            if not decision.done():
                decision.cancel()
        if decision.done() and not decision.cancelled():
            return decision.result()
        raise ConnectionClosedError(None, None)
