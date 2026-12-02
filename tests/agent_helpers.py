"""Shared setup for the agent's tests: the operations with everything around them (a real
CSMS, the incident log, the detector, an approver that answers as told), under virtual time."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fakes import HEARTBEAT_INTERVAL, CsmsHarness, wait_until
from fault_helpers import CP_1, DEFAULT_SHEET
from manual_time import ManualTime
from ocpp_ops.agent.approval import Answer, ApprovalRequest
from ocpp_ops.agent.detector import Detector
from ocpp_ops.agent.incidents import Event, Incident, IncidentLog, Symptom
from ocpp_ops.agent.operations import Operations
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.message_log import LogRecord
from session_helpers import IDLE
from sim import asleep, read_log

RUNBOOKS = Path(__file__).parent.parent / "docs" / "runbooks"
YES, NO = Answer.APPROVED, Answer.DECLINED


class Scripted:
    """An approver that gives the answers it was told to, in order, and remembers what it
    was asked. With no answer left, it stays silent."""

    name = "scripted"

    def __init__(self) -> None:
        self.answers: list[Answer] = []
        self.requests: list[ApprovalRequest] = []
        self.before_answering: Callable[[], None] | None = None

    async def decide(self, request: ApprovalRequest) -> Answer:
        self.requests.append(request)
        if not self.answers:
            await asyncio.Event().wait()
        if self.before_answering is not None:
            self.before_answering()
        return self.answers.pop(0)


@dataclass
class Desk:
    """Everything a test needs: the operations, and what is around them."""

    time: ManualTime
    csms: CsmsHarness
    log: IncidentLog
    detector: Detector
    approver: Scripted
    ops: Operations
    charger: VirtualCharger | None = None

    def incident(
        self, symptom: Symptom, connector_id: int | None, runbook: str | None = None
    ) -> Incident:
        incident = self.log.open(("CP_1", connector_id, symptom), "seen by a test", {}, "a test")
        if runbook is not None:
            self.log.record(
                incident.id, Event.RUNBOOK_CHOSEN, "agent:test", runbook=runbook, reason="x"
            )
        return incident

    def sent(self, action: str) -> list[LogRecord]:
        """CALLs of this action that left the CSMS for the charger."""
        return [
            record
            for record in read_log(self.csms.log_path)
            if (record.direction, record.message_type, record.action) == ("out", "CALL", action)
        ]

    def events(self, incident: Incident) -> list[str]:
        return [event.event.value for event in incident.events[1:]]  # after "opened"

    async def let_pass(self, operation: Awaitable[Any], sleepers: int = IDLE) -> Any:
        """Run an operation that waits on virtual time (a wait, an approval timeout):
        move time one timer at a time until it is done."""
        assert self.charger is not None
        task = asyncio.ensure_future(operation)
        central_system = self.csms.central_system
        while True:
            await wait_until(
                lambda: (
                    task.done()
                    or asleep(self.time, sleepers + 1, self.charger, central_system=central_system)
                )  # type: ignore[arg-type]
            )
            if task.done():
                return task.result()
            self.time.advance_to_next()


def make_desk(time: ManualTime, csms: CsmsHarness, log: IncidentLog) -> Desk:
    sheets = {"CP_1": DEFAULT_SHEET}
    detector = Detector(
        [CP_1], csms.registry, HEARTBEAT_INTERVAL, sheets, log, Thresholds.demo(), time, time.sleep,
        lambda incident: None,
    )  # fmt: skip
    approver = Scripted()
    ops = Operations(
        csms.central_system, [CP_1], HEARTBEAT_INTERVAL, sheets, csms.log_path, log, detector,
        approver, time, time.sleep, RUNBOOKS, "agent:test",
    )  # fmt: skip
    return Desk(time, csms, log, detector, approver, ops)
