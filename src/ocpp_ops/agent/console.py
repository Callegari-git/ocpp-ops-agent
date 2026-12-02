"""The operator console: the detector, the incident log, the tools and the agent, wired to a
running CSMS.

The detector opens incidents and queues them; the agent works them one at a time through
the MCP server; every event of the incident log is printed as one line, so whoever sits at
the terminal sees what is seen, decided and done (and answers the approval prompts there).
"""

import asyncio
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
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
    limits = limits or Limits()
    queue: asyncio.Queue[Incident] = asyncio.Queue()
    with (
        IncidentLog(incident_log, now, lambda event: write(describe(event))) as incidents,
        _transcript(transcript) as written,
    ):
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
        )
        system = system_prompt(runbooks, thresholds, limits.turns, limits.tokens, limits.seconds)
        agent = Agent(
            build_server(operations), model, operations, incidents, system, now, limits, written
        )
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(detector.run())
            tasks.create_task(agent.run(queue))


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
