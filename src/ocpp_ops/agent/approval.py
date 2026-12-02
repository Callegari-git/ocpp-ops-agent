"""Approval: a human's yes or no before a risky action is sent.

One interface for whoever answers. In the demo it is the operator, at a y/n prompt in the
console's terminal. In evaluation it is a simulated approver built from the ground truth
(ocpp_ops/eval/approver.py), which answers through the same interface: whoever asks cannot
tell the two apart. An answer is "approved" or "declined" and nothing else: a free-text
reason from the simulated approver would be a channel for ground truth.

Every request and its answer are recorded by the caller (the incident log): the share of
requests that were right, per action type, is how autonomy is earned later.
"""

import asyncio
import sys
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from ocpp_ops.clock import Sleep

# How long a request waits for its answer before the requester is told there was none.
APPROVAL_TIMEOUT_S = 300.0
# How the incident log marks the approver of a request that got no answer: nobody judged
# it, so it is left out of the share of correct approval requests.
NO_ANSWER_MARK = "(no answer)"


class Answer(StrEnum):
    APPROVED = "approved"
    DECLINED = "declined"
    NO_ANSWER = "no answer"  # nobody answered in time (see ask())


@dataclass(frozen=True)
class ApprovalRequest:
    incident_id: str
    action: str  # as in the incident log: "reset", "change_availability", ...
    charger_id: str
    connector_id: int | None  # None: the charger as a whole
    parameters: Mapping[str, Any]  # e.g. {"type": "Soft"}, {"in_service": True}
    reason: str  # the requester's own words


class Approver(Protocol):
    name: str  # "console", "simulated": who answered, for the incident log

    async def decide(self, request: ApprovalRequest) -> Answer: ...


async def ask(
    approver: Approver,
    request: ApprovalRequest,
    sleep: Sleep,
    timeout_s: float = APPROVAL_TIMEOUT_S,
) -> Answer:
    """The approver's answer, or NO_ANSWER after `timeout_s` on the injected clock."""
    answer = asyncio.ensure_future(approver.decide(request))
    timer = asyncio.ensure_future(sleep(timeout_s))
    try:
        await asyncio.wait({answer, timer}, return_when=asyncio.FIRST_COMPLETED)
        return answer.result() if answer.done() else Answer.NO_ANSWER
    finally:
        answer.cancel()
        timer.cancel()


def describe(request: ApprovalRequest) -> str:
    """What the operator reads before answering: the action, where, and why."""
    where = "whole charger" if request.connector_id in (None, 0) else str(request.connector_id)
    parameters = ", ".join(f"{name}={value}" for name, value in request.parameters.items())
    return "\n".join(
        [
            f"Approval needed ({request.incident_id})",
            f"  action:    {request.action}" + (f" ({parameters})" if parameters else ""),
            f"  charger:   {request.charger_id}",
            f"  connector: {where}",
            f"  reason:    {request.reason}",
        ]
    )


_YES, _NO = frozenset({"y", "yes"}), frozenset({"n", "no"})


class ConsoleApprover:
    """A y/n prompt. `write` prints, `read_line` waits for a line (without its newline;
    None when the input is closed): injected, so tests answer for the operator."""

    name = "console"

    def __init__(
        self, write: Callable[[str], None], read_line: Callable[[], Awaitable[str | None]]
    ) -> None:
        self._write = write
        self._read_line = read_line

    async def decide(self, request: ApprovalRequest) -> Answer:
        self._write(describe(request))
        while True:
            self._write("Approve? [y/n] ")
            line = await self._read_line()
            if line is None:
                # Nobody can answer (input closed, e.g. a run piped from a script): never
                # read silence as a yes.
                self._write("No input: declined.")
                return Answer.DECLINED
            word = line.strip().lower()
            if word in _YES:
                return Answer.APPROVED
            if word in _NO:
                return Answer.DECLINED
            self._write("Please answer y or n.")


class StdinLines:
    """Lines typed on the terminal, for ConsoleApprover's `read_line`.

    One daemon thread reads stdin for the life of the process and queues the lines: a
    blocking readline() cannot be cancelled, so a prompt that timed out must not leave a
    reader behind that would swallow the next answer. A line typed before a prompt is not
    an answer to it: read() starts from an empty queue.
    """

    def __init__(self) -> None:
        self._lines: asyncio.Queue[str | None] | None = None

    async def read(self) -> str | None:
        if self._lines is None:
            self._lines = asyncio.Queue()
            loop = asyncio.get_running_loop()
            thread = threading.Thread(target=self._pump, args=(loop, self._lines), daemon=True)
            thread.start()
        while not self._lines.empty():
            self._lines.get_nowait()
        return await self._lines.get()

    @staticmethod
    def _pump(loop: asyncio.AbstractEventLoop, lines: "asyncio.Queue[str | None]") -> None:
        for line in sys.stdin:
            loop.call_soon_threadsafe(lines.put_nowait, line.rstrip("\n"))
        loop.call_soon_threadsafe(lines.put_nowait, None)  # end of input
