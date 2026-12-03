"""Shared setup for the agent's tests: the operations with everything around them (a real
CSMS, the incident log, the detector, an approver that answers as told), under virtual time."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fakes import HEARTBEAT_INTERVAL, CsmsHarness, wait_until
from fault_helpers import CP_1, DEFAULT_SHEET, INJECT_AT, expected_timers, run_for
from ground_truth_guard import ground_truth_in, ground_truth_in_jsonl
from ocpp_ops.agent.approval import Answer, ApprovalRequest
from ocpp_ops.agent.detector import Detector
from ocpp_ops.agent.incidents import Event, Incident, IncidentLog, Symptom
from ocpp_ops.agent.loop import Agent, Limits, State
from ocpp_ops.agent.mcp_server import build_server
from ocpp_ops.agent.model import ModelClient
from ocpp_ops.agent.operations import Operations
from ocpp_ops.agent.prompt import system_prompt
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.agent.transcript import Transcript
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.eval.approver import SimulatedApprover
from ocpp_ops.eval.rest import link_at_rest
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.message_log import LogRecord
from ocpp_ops.virtual_time import ManualTime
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
    approver: Any  # a Scripted one, unless a test gives its own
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

    async def let_pass(
        self,
        operation: Awaitable[Any],
        sleepers: int | Callable[[], int] = IDLE,
        parked: Callable[[], bool] = lambda: True,
    ) -> Any:
        """Run something that waits on virtual time (a wait, an approval timeout, a whole
        incident worked by the agent): move time one timer at a time until it is done.

        Time only moves when everything is at rest: the charger's own timers (`sleepers`,
        a number or a function when it changes on the way) plus the one the operation is
        waiting on, no CALL or command in flight, and `parked()` (e.g. the agent is inside
        a tool, the charger's link is at rest)."""
        charger = self.charger
        assert charger is not None
        task = asyncio.ensure_future(operation)
        central_system = self.csms.central_system
        expected = sleepers if callable(sleepers) else lambda: sleepers

        def at_rest() -> bool:
            counted = asleep(self.time, expected() + 1, charger, central_system=central_system)
            return counted and parked()

        while True:
            await wait_until(lambda: task.done() or at_rest())
            if task.done():
                return task.result()
            self.time.advance_to_next()


def make_desk(time: ManualTime, csms: CsmsHarness, log: IncidentLog, approver: Any = None) -> Desk:
    sheets = {"CP_1": DEFAULT_SHEET}
    detector = Detector(
        [CP_1], csms.registry, HEARTBEAT_INTERVAL, sheets, log, Thresholds.demo(), time, time.sleep,
        lambda incident: None,
    )  # fmt: skip
    approver = approver or Scripted()
    ops = Operations(
        csms.central_system, [CP_1], HEARTBEAT_INTERVAL, sheets, csms.log_path, log, detector,
        approver, time, time.sleep, RUNBOOKS, "agent:test",
    )  # fmt: skip
    return Desk(time, csms, log, detector, approver, ops)


def make_agent(
    desk: Desk,
    model: ModelClient,
    limits: Limits | None = None,
    transcript: Transcript | None = None,
) -> Agent:
    """The agent over the desk's operations, through a real MCP server."""
    limits = limits or Limits()
    system = system_prompt(RUNBOOKS, Thresholds.demo(), limits.turns, limits.tokens, limits.seconds)
    server = build_server(desk.ops)
    return Agent(server, model, desk.ops, desk.log, system, desk.time, limits, transcript)


async def work_incident(
    time: ManualTime,
    csms: CsmsHarness,
    charger: VirtualCharger,
    engine: FaultEngine,
    tmp_path: Path,
    model: ModelClient,
    after_injection_s: float,
    limits: Limits | None = None,
) -> tuple[Desk, Incident]:
    """Let the problem appear, let the detector raise it, let the agent work it. The
    approver is the simulated one, answering from the engine's ground truth."""
    log = IncidentLog(tmp_path / "incidents.jsonl", time)
    desk = make_desk(time, csms, log, approver=SimulatedApprover(engine))
    desk.charger = charger
    await run_for(time, charger, engine, INJECT_AT + after_injection_s)
    [incident] = desk.detector.check()
    transcript = Transcript(tmp_path / "transcript.jsonl")
    agent = make_agent(desk, model, limits, transcript)

    def parked() -> bool:
        return agent.state == State.TOOL and link_at_rest(charger) and engine.injecting == 0

    await desk.let_pass(agent.work(incident), lambda: expected_timers(charger, engine), parked)
    desk.detector.check()
    log.close_file()
    # Nothing the model was sent names what was planted, and nothing on the record does.
    sent = getattr(model, "everything_it_was_sent", lambda: "")()
    assert ground_truth_in(sent) == []
    assert ground_truth_in_jsonl(log.path.read_text()) == []
    transcript.close()
    assert ground_truth_in_jsonl(transcript.path.read_text()) == []
    return desk, incident
