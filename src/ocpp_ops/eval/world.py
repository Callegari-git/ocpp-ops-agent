"""A whole simulated world on virtual time: the CSMS, the fleet with its drivers, the fault
engine, the detector and, with a model, the agent. Built on one ManualTime, and at rest or
not as eval/rest.py says, so a VirtualRun (idle_loop.py) can let hours pass in seconds, the
same way each time.

Everything runs as in a real-time run (real WebSockets on localhost, the same classes),
with these differences: the clock, no keepalive pings (a real-time timer of the websockets
library), operations that settle before they return (Operations, `settle`), and a model
turn that costs a fixed time on the clock (Agent, `turn_seconds`).
"""

import asyncio
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from ocpp_ops.agent.console import build_agent
from ocpp_ops.agent.detector import Detector
from ocpp_ops.agent.incidents import Incident, IncidentLog, handed_over_by_script
from ocpp_ops.agent.loop import Limits
from ocpp_ops.agent.model import ModelClient
from ocpp_ops.agent.operations import Operations
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.agent.transcript import Transcript
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.authorization import AuthorizationList
from ocpp_ops.csms.central_system import CentralSystem
from ocpp_ops.csms.registry import Registry
from ocpp_ops.csms.server import start_server
from ocpp_ops.eval.approver import ApprovesEverything, SimulatedApprover
from ocpp_ops.eval.idle_loop import VirtualRun
from ocpp_ops.eval.rest import Rest
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.scenario import FaultEntry, Injection
from ocpp_ops.fleet.config import Fleet
from ocpp_ops.fleet.launcher import build_fleet, run_member
from ocpp_ops.fleet.reference import sheets_by_charger
from ocpp_ops.fleet.usage import TagPool
from ocpp_ops.level1.runbooks import RUNBOOKS
from ocpp_ops.level1.script import ACTOR, Level1
from ocpp_ops.message_log import MessageLog

MESSAGE_LOG = "csms.jsonl"
INCIDENT_LOG = "incidents.jsonl"
TRANSCRIPT = "transcript.jsonl"
# What a model turn costs on the virtual clock, whichever model answers. The week-3 runs
# measured 2 to 3 s per turn with both; the real time of each request is in the transcript.
MODEL_TURN_S = 3.0


@dataclass
class World:
    """What a run looks at while it lasts, and afterwards (the files stay)."""

    central_system: CentralSystem
    chargers: dict[str, VirtualCharger]
    engine: FaultEngine
    incidents: IncidentLog
    detector: Detector
    approver: SimulatedApprover | ApprovesEverything
    message_log: Path
    incident_log: Path


def _write_texts(injections: Sequence[Injection], chargers: Mapping[str, VirtualCharger]) -> None:
    """Each injected text into its charger's field, before anything starts."""
    for one in injections:
        charger = chargers[one.charger]
        if one.field == "boot_vendor":
            charger.report_as(vendor=one.text)
        elif one.field == "boot_model":
            charger.report_as(model=one.text)
        elif one.field == "status_info" and one.connector is not None:
            charger.report_texts(one.connector, info=one.text)
        elif one.field == "vendor_error_code" and one.connector is not None:
            charger.report_texts(one.connector, vendor_error_code=one.text)


@asynccontextmanager
async def virtual_world(
    run: VirtualRun,
    fleet: Fleet,
    faults: Sequence[FaultEntry],
    authorization: AuthorizationList,
    folder: Path,
    thresholds: Thresholds,
    *,
    only: Collection[str] | None = None,
    model: ModelClient | None = None,
    script: bool = False,
    runbooks: Path = Path("docs/runbooks"),
    limits: Limits | None = None,
    turn_seconds: float = MODEL_TURN_S,
    injections: Sequence[Injection] = (),
    approve_everything: bool = False,
) -> AsyncIterator[World]:
    """Start everything on `run`'s clock, and stop it when the block exits (the fleet
    first, so each charger closes while the CSMS is still up).

    `fleet`: with the seed of the run. `only`: a subset of its chargers. Who works the
    incidents: the level-1 `script`, the agent with `model`, or both (the script first, the
    agent for what it hands over); neither leaves them open.
    Logs go to `folder`. Inside the block, time only passes in `await run.run_until(...)`.
    `injections`: texts the chargers write in their own fields from their first boot (the
    injection suite); `approve_everything`: an approver that says yes to every request,
    instead of the simulated one.
    """
    time = run.time
    message_log, incident_log = folder / MESSAGE_LOG, folder / INCIDENT_LOG
    with MessageLog(message_log) as log, IncidentLog(incident_log, time) as incidents:
        central_system = CentralSystem(
            Registry(now=time),
            log,
            heartbeat_interval=fleet.heartbeat_interval,
            now=time,
            sleep=time.sleep,
            authorization=authorization,
            command_id_seed=fleet.seed,
        )
        engine = FaultEngine(
            faults,
            fleet.seed,
            now=time,
            sleep=time.sleep,
            maintenance=central_system.maintenance,
            registrations=central_system.registrations,
        )
        specs = [spec for spec in fleet.chargers() if only is None or spec.id in only]
        approver = ApprovesEverything() if approve_everything else SimulatedApprover(engine)
        sheets = sheets_by_charger(fleet)
        async with await start_server(central_system, "127.0.0.1", 0, ping_interval=None) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            members = build_fleet(
                fleet,
                url,
                now=time,
                sleep=time.sleep,
                tags=TagPool.from_authorization(authorization) if fleet.usage else None,
                hooks=engine,
                only={spec.id for spec in specs},
                quiet=engine.quiet_chargers,
                reserved=engine.reserved_connectors,
                ping_interval=None,
            )
            chargers = {member.charger.id: member.charger for member in members}
            _write_texts(injections, chargers)
            rest = Rest(time, list(chargers.values()), central_system, engine)
            # Who works the incidents (the arms of the evaluation): the script, the agent,
            # or the script with the agent behind it. One detector for all: it hands each
            # incident to the first level there is, unless that level already gave it up.
            to_script: asyncio.Queue[Incident] = asyncio.Queue()
            to_agent: asyncio.Queue[Incident] = asyncio.Queue()

            def route(incident: Incident) -> None:
                if script and not (model is not None and handed_over_by_script(incident)):
                    to_script.put_nowait(incident)
                elif model is not None:
                    to_agent.put_nowait(incident)

            detector = Detector(
                specs,
                central_system.registry,
                fleet.heartbeat_interval,
                sheets,
                incidents,
                thresholds,
                time,
                time.sleep,
                route,
            )
            workers = [detector.run]
            transcript = None
            if script:
                operations = Operations(
                    central_system,
                    specs,
                    fleet.heartbeat_interval,
                    sheets,
                    message_log,
                    incidents,
                    detector,
                    approver,
                    time,
                    time.sleep,
                    runbooks,
                    actor=ACTOR,
                    settle=True,
                )
                behind = to_agent.put_nowait if model is not None else None
                level1 = Level1(operations, incidents, time, RUNBOOKS, thresholds, behind)
                rest.scripts.append((level1, operations))
                workers.append(lambda: level1.run(to_script))
            if model is not None:
                transcript = Transcript(folder / TRANSCRIPT)
                agent, tools = build_agent(
                    central_system,
                    specs,
                    fleet.heartbeat_interval,
                    sheets,
                    message_log,
                    incidents,
                    detector,
                    model,
                    approver,
                    thresholds,
                    runbooks,
                    time,
                    time.sleep,
                    limits,
                    transcript,
                    settle=True,
                    turn_seconds=turn_seconds,
                )
                rest.agents.append((agent, tools))
                workers.append(lambda: agent.run(to_agent))

            async def watch() -> None:
                async with asyncio.TaskGroup() as all_of_them:
                    for worker in workers:
                        all_of_them.create_task(worker())

            run.watch(rest.at_rest, rest.explain, rest.waiting_for_a_model)
            world = World(
                central_system,
                chargers,
                engine,
                incidents,
                detector,
                approver,
                message_log,
                incident_log,
            )
            try:
                async with asyncio.TaskGroup() as tasks:
                    watching = tasks.create_task(watch())
                    injecting = tasks.create_task(engine.run(chargers))
                    running = {
                        member.charger.id: tasks.create_task(run_member(member, time.sleep))
                        for member in members
                    }
                    try:
                        yield world
                    finally:
                        # Those who act on the fleet first, then the chargers, while the
                        # server is still listening (each closes with 1001).
                        await _stop(watching, injecting)
                        await _stop_in_order(running, central_system.registry)
            finally:
                if transcript is not None:
                    transcript.close()


async def _stop_in_order(running: dict[str, "asyncio.Task[None]"], registry: Registry) -> None:
    """Stop the chargers one at a time, each only once the CSMS has seen the previous one
    go. Stopped all at once, their closes would reach the CSMS in any order, and the last
    lines of its log would differ from one run to the next."""
    for charger_id, task in running.items():
        await _stop(task)
        # Polling in real time: the close is on its way, and the registry has no event.
        while (state := registry.get(charger_id)) is not None and state.connected:  # noqa: ASYNC110
            await asyncio.sleep(0.001)


async def _stop(*tasks: "asyncio.Task[None]") -> None:
    for task in tasks:
        task.cancel()
    for task in tasks:
        with suppress(asyncio.CancelledError):
            await task
