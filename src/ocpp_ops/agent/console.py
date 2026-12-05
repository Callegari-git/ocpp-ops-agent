"""The operator console: the detector, the incident log, the tools and the agent, wired to a
running CSMS.

The detector opens incidents and queues them; the agent works them one at a time through
the MCP server; every event of the incident log is printed as one line, so whoever sits at
the terminal sees what is seen, decided and done (and answers the approval prompts there).
"""

import asyncio
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ocpp_ops.agent.approval import Approver
from ocpp_ops.agent.detector import Detector
from ocpp_ops.agent.incidents import Event, Incident, IncidentEvent, IncidentLog
from ocpp_ops.agent.loop import Agent, Limits
from ocpp_ops.agent.mcp_server import build_server
from ocpp_ops.agent.model import ModelClient
from ocpp_ops.agent.operations import Operations
from ocpp_ops.agent.prompt import system_prompt
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.agent.transcript import Transcript
from ocpp_ops.clock import Clock, Sleep
from ocpp_ops.csms.central_system import CentralSystem
from ocpp_ops.fleet.config import ChargerSpec


async def run_console(
    central_system: CentralSystem,
    specs: Sequence[ChargerSpec],
    heartbeat_interval: int,
    sheets: Mapping[str, Mapping[str, str]],
    message_log: Path,
    incident_log: Path,
    model: ModelClient,
    approver: Approver,
    thresholds: Thresholds,
    runbooks: Path,
    now: Clock,
    sleep: Sleep,
    write: Callable[[str], None],
    limits: Limits | None = None,
    transcript: Path | None = None,
) -> None:
    """Detect, hand over, work: until cancelled. `message_log`: the CSMS's JSONL log;
    `incident_log`: where the incident log is written; `write` prints a line;
    `transcript`: where the model's requests and replies are written, if given."""
    with (
        IncidentLog(incident_log, now, lambda event: write(describe(event))) as incidents,
        _transcript(transcript) as written,
    ):
        console = build_console(
            central_system,
            specs,
            heartbeat_interval,
            sheets,
            message_log,
            incidents,
            model,
            approver,
            thresholds,
            runbooks,
            now,
            sleep,
            limits,
            written,
        )
        await console.run()


@dataclass
class Console:
    """The parts of a console, wired together."""

    detector: Detector
    operations: Operations
    agent: Agent
    queue: asyncio.Queue[Incident]  # from the detector to the agent

    async def run(self) -> None:
        """Detect, hand over, work: until cancelled."""
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.detector.run())
            tasks.create_task(self.agent.run(self.queue))


def build_console(
    central_system: CentralSystem,
    specs: Sequence[ChargerSpec],
    heartbeat_interval: int,
    sheets: Mapping[str, Mapping[str, str]],
    message_log: Path,
    incidents: IncidentLog,
    model: ModelClient,
    approver: Approver,
    thresholds: Thresholds,
    runbooks: Path,
    now: Clock,
    sleep: Sleep,
    limits: Limits | None = None,
    transcript: Transcript | None = None,
    settle: bool = False,
    turn_seconds: float = 0.0,
) -> Console:
    """The detector, the operations and the agent on one CSMS and one incident log, not
    started. For runs on virtual time: `settle` (see Operations) and `turn_seconds`, what
    a model turn costs on the clock (see Agent)."""
    limits = limits or Limits()
    queue: asyncio.Queue[Incident] = asyncio.Queue()
    detector = Detector(
        list(specs),
        central_system.registry,
        heartbeat_interval,
        sheets,
        incidents,
        thresholds,
        now,
        sleep,
        queue.put_nowait,
    )
    agent, operations = build_agent(
        central_system,
        specs,
        heartbeat_interval,
        sheets,
        message_log,
        incidents,
        detector,
        model,
        approver,
        thresholds,
        runbooks,
        now,
        sleep,
        limits,
        transcript,
        settle,
        turn_seconds,
    )
    return Console(detector, operations, agent, queue)


@contextmanager
def _transcript(path: Path | None) -> Iterator[Transcript | None]:
    if path is None:
        yield None
        return
    with Transcript(path) as transcript:
        yield transcript


def describe(event: IncidentEvent) -> str:
    """One line per incident event, for the terminal."""
    where = event.charger_id
    if event.connector_id is not None:
        where += f"/{event.connector_id}"
    head = f"{event.at:%H:%M:%S} {event.incident_id} {where} {event.event.value}"
    text = _text(event)
    return f"{head}: {text}" if text else head


def _text(event: IncidentEvent) -> str:
    d = event.details
    if event.event == Event.OPENED:
        return f"{d['symptom']} ({d['detail']})"
    if event.event == Event.RUNBOOK_CHOSEN:
        return d["runbook"]
    if event.event == Event.EVIDENCE_READ:
        return f"{d['tool']} {d['shown']}".strip()
    if event.event == Event.ACTION_PROPOSED:
        kind = "dry-run of " if d["dry_run"] else ""
        return f"{kind}{d['action']} {d['parameters']} ({d['reason']})"
    if event.event in (Event.ACTION_APPROVED, Event.ACTION_REFUSED):
        return f"{d['action']}, by {d['approver']}"
    if event.event == Event.ACTION_BLOCKED:
        return f"{d['action']}: {d['reason']}"
    if event.event == Event.ACTION_APPLIED:
        return f"{d['action']} {d['parameters']} -> {d['answer']}"
    if event.event == Event.VERIFICATION:
        result = "passed" if d["passed"] else "failed"
        return f"{result} after {d['waited_s']} s ({d['checked']})"
    if event.event == Event.ESCALATED:
        return f"{d['family'] or d['cause']}: {d['diagnosis']}"
    if event.event == Event.CLOSED:
        cost = d["usage"].get("cost_usd")
        spent = "" if cost is None else f" [{d['usage'].get('turns')} turns, ${cost:.4f}]"
        return f"{d['outcome']}: {d['summary']}{spent}"
    if event.event == Event.REOPENED:
        return f"{d['reason']} (was: {d['previous_outcome']})"
    return str(d.get("detail", ""))


def build_agent(
    central_system: CentralSystem,
    specs: Sequence[ChargerSpec],
    heartbeat_interval: int,
    sheets: Mapping[str, Mapping[str, str]],
    message_log: Path,
    incidents: IncidentLog,
    detector: Detector,
    model: ModelClient,
    approver: Approver,
    thresholds: Thresholds,
    runbooks: Path,
    now: Clock,
    sleep: Sleep,
    limits: Limits | None = None,
    transcript: Transcript | None = None,
    settle: bool = False,
    turn_seconds: float = 0.0,
) -> tuple[Agent, Operations]:
    """The agent and the operations its tools call, on a detector that somebody else
    runs: the agent works whatever incidents it is given (Agent.run(queue))."""
    limits = limits or Limits()
    operations = Operations(
        central_system,
        specs,
        heartbeat_interval,
        sheets,
        message_log,
        incidents,
        detector,
        approver,
        now,
        sleep,
        runbooks,
        actor=f"agent:{model.name}",
        settle=settle,
    )
    system = system_prompt(runbooks, thresholds, limits.turns, limits.tokens, limits.seconds)
    agent = Agent(
        build_server(operations),
        model,
        operations,
        incidents,
        system,
        now,
        limits,
        transcript,
        sleep,
        turn_seconds,
    )
    return agent, operations
