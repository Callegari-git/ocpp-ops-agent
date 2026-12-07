"""Run a fleet of virtual chargers: python -m ocpp_ops.fleet --fleet fleet.yaml

By default an embedded CSMS is started in the same process. With --csms-url the fleet
connects to an external CSMS instead.
"""

import argparse
import asyncio
import logging
import sys
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from ocpp_ops.agent.anthropic_model import (
    KEY_VARIABLE,
    MODELS,
    AnthropicModel,
    MissingKeyError,
    key_from_environment,
)
from ocpp_ops.agent.approval import Approver, ConsoleApprover, StdinLines
from ocpp_ops.agent.console import run_console
from ocpp_ops.agent.incidents import read_incident_log
from ocpp_ops.agent.model import ModelClient
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.clock import utc_now
from ocpp_ops.csms.authorization import (
    AuthorizationFileError,
    AuthorizationList,
    load_authorization_list,
)
from ocpp_ops.csms.central_system import CentralSystem
from ocpp_ops.csms.registry import Registry
from ocpp_ops.csms.server import start_server
from ocpp_ops.eval.approver import SimulatedApprover
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.evaluate import evaluate
from ocpp_ops.faults.ground_truth import ground_truth, write_ground_truth
from ocpp_ops.faults.scenario import LoadedScenario, ScenarioFileError, load_scenario
from ocpp_ops.fleet.config import ChargerSpec, Fleet, FleetFileError, load_fleet
from ocpp_ops.fleet.launcher import FleetMember, build_fleet, run_fleet
from ocpp_ops.fleet.reference import sheets_by_charger
from ocpp_ops.fleet.status_grid import show_status
from ocpp_ops.fleet.status_rows import ChargerRow, rows_from_chargers, rows_from_registry
from ocpp_ops.fleet.usage import TagPool
from ocpp_ops.message_log import MessageLog, read_log

logger = logging.getLogger("ocpp_ops.fleet")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m ocpp_ops.fleet", description=__doc__)
    parser.add_argument("--fleet", type=Path, default=Path("fleet.yaml"), help="fleet file")
    parser.add_argument(
        "--csms-url",
        default=None,
        help="connect to this external CSMS instead of starting the embedded one",
    )
    parser.add_argument(
        "--port", type=int, default=9000, help="embedded CSMS port (0 picks a free port)"
    )
    parser.add_argument(
        "--id-tags",
        type=Path,
        default=Path("id_tags.yaml"),
        help="authorization list of the embedded CSMS; with usage, also the tags drivers present",
    )
    parser.add_argument("--log-dir", type=Path, default=Path("logs"), help="JSONL log directory")
    parser.add_argument(
        "--scenario",
        type=Path,
        default=None,
        help="run a fault scenario (embedded CSMS only); its fleet replaces --fleet",
    )
    parser.add_argument(
        "--duration",
        type=_positive_seconds,
        default=None,
        help="stop cleanly after this many seconds, as Ctrl+C would (default: run until "
        "Ctrl+C). A job started with `&` from a script ignores Ctrl+C/SIGINT",
    )
    parser.add_argument(
        "--ground-truth-dir",
        type=Path,
        default=Path("ground_truth"),
        help="where a scenario's result file goes (kept apart from the logs)",
    )
    parser.add_argument(
        "--agent",
        action="store_true",
        help="run the operations agent on the embedded CSMS: a detector opens incidents, "
        f"the agent works them with its tools. Needs an API key in {KEY_VARIABLE}",
    )
    parser.add_argument("--model", choices=MODELS, default=MODELS[0], help="the agent's model")
    parser.add_argument(
        "--approver",
        choices=("console", "simulated"),
        default="console",
        help="who answers approval requests: you, at a y/n prompt (console), or the "
        "simulated approver of a scenario (evaluation runs)",
    )
    parser.add_argument(
        "--thresholds",
        choices=tuple(_THRESHOLDS),
        default="rb00",
        help="when a symptom opens an incident: the runbooks' defaults (rb00), or values "
        "for runs of a few minutes (demo)",
    )
    parser.add_argument(
        "--runbooks", type=Path, default=Path("docs/runbooks"), help="the operator runbooks"
    )
    return parser.parse_args(argv)


_THRESHOLDS = {"rb00": Thresholds.rb00, "demo": Thresholds.demo}


@dataclass(frozen=True)
class AgentOptions:
    """The agent's part of a run."""

    model: ModelClient
    approver: str  # "console" or "simulated"
    thresholds: Thresholds
    runbooks: Path


def _positive_seconds(text: str) -> float:
    seconds = float(text)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("must be more than 0 seconds")
    return seconds


def _log_file(log_dir: Path, name: str) -> Path:
    return log_dir / f"{name}-{utc_now():%Y%m%dT%H%M%SZ}.jsonl"


async def run_embedded(
    fleet: Fleet,
    port: int,
    log_dir: Path,
    authorization: AuthorizationList,
    scenario: LoadedScenario | None = None,
    ground_truth_dir: Path = Path("ground_truth"),
    agent: AgentOptions | None = None,
) -> None:
    """Embedded CSMS + fleet. The CSMS-side log records every message.

    On Ctrl+C the fleet stops first (each charger closes with 1001 while the server is still
    up), then the server closes, then the log file.

    With a scenario (whose fleet is `fleet`): only its chargers run, the fault engine
    injects its faults, and on exit the evaluation goes to a ground-truth file.
    """
    with MessageLog(_log_file(log_dir, "csms")) as log:
        central_system = CentralSystem(
            Registry(now=utc_now),
            log,
            heartbeat_interval=fleet.heartbeat_interval,
            now=utc_now,
            sleep=asyncio.sleep,
            authorization=authorization,
            # Part of the seeded run, like the chargers' own message ids.
            command_id_seed=fleet.seed,
        )
        engine = None
        if scenario is not None:
            engine = FaultEngine(
                scenario.scenario.faults,
                scenario.fleet.seed,
                now=utc_now,
                sleep=asyncio.sleep,
                maintenance=central_system.maintenance,
                registrations=central_system.registrations,
            )
        server = await start_server(central_system, "127.0.0.1", port)
        async with server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            logger.info("Embedded CSMS listening on %s (log: %s)", url, log.path)
            specs = scenario.chargers() if scenario is not None else fleet.chargers()
            members = build_fleet(
                fleet,
                url,
                now=utc_now,
                sleep=asyncio.sleep,
                tags=_tags(fleet, authorization),
                hooks=engine,
                only={spec.id for spec in specs},
                quiet=engine.quiet_chargers if engine is not None else (),
                reserved=engine.reserved_connectors if engine is not None else (),
            )
            chargers = {member.charger.id: member.charger for member in members}
            also: list[Callable[[], Coroutine[Any, Any, None]]] = []
            if engine is not None:
                also.append(lambda: engine.run(chargers))
            incident_log = None
            if agent is not None:
                incident_log = written = _log_file(log_dir, "incidents")
                also.append(
                    lambda: _console(agent, central_system, fleet, specs, log.path, written, engine)
                )
            try:
                await _run_with_status(
                    members,
                    lambda: rows_from_registry(
                        specs, central_system.registry, fleet.heartbeat_interval
                    ),
                    also=also,
                    # The agent's lines and prompts share the terminal: no grid then.
                    plain=agent is not None,
                )
            finally:
                # Also on Ctrl+C (the usual end of a run): the fleet has stopped, the
                # registry and the log are still there to evaluate.
                if scenario is not None and engine is not None:
                    _write_result(scenario, engine, chargers, central_system, log.path,
                                  ground_truth_dir, incident_log)  # fmt: skip


def _console(
    agent: AgentOptions,
    central_system: CentralSystem,
    fleet: Fleet,
    specs: list[ChargerSpec],
    message_log: Path,
    incident_log: Path,
    engine: FaultEngine | None,
) -> Coroutine[Any, Any, None]:
    """The agent's console on this CSMS. The simulated approver is built here, outside the
    agent's own package: it is the only part that sees the scenario's ground truth."""
    approver: Approver
    if agent.approver == "simulated":
        assert engine is not None  # checked in main()
        approver = SimulatedApprover(engine)
    else:
        approver = ConsoleApprover(print, StdinLines().read)
    return run_console(
        central_system,
        specs,
        fleet.heartbeat_interval,
        sheets_by_charger(fleet),
        message_log,
        incident_log,
        agent.model,
        approver,
        agent.thresholds,
        agent.runbooks,
        utc_now,
        asyncio.sleep,
        print,
        # Next to the incident log, with the same time in its name.
        transcript=incident_log.with_name(incident_log.name.replace("incidents", "transcript")),
    )


def _write_result(
    scenario: LoadedScenario,
    engine: FaultEngine,
    chargers: dict[str, VirtualCharger],
    central_system: CentralSystem,
    log_path: Path,
    ground_truth_dir: Path,
    incident_log: Path | None = None,
) -> None:
    """`incident_log`: when the agent ran, what it did goes into the evaluation."""
    now = utc_now()
    worked = incident_log is not None and incident_log.exists()
    outcomes = evaluate(
        engine,
        chargers,
        central_system.registry,
        sheets_by_charger(scenario.fleet),
        read_log(log_path),
        now,
        read_incident_log(incident_log) if worked and incident_log else None,
    )
    name = scenario.scenario.name
    path = ground_truth_dir / f"{name}-{now:%Y%m%dT%H%M%SZ}.json"
    write_ground_truth(path, ground_truth(name, scenario.fleet.seed, engine.placed, outcomes))
    # Printed, not logged: with the grid on, INFO logging is off.
    print(f"Ground truth: {path}", file=sys.stderr)


async def run_external(
    fleet: Fleet, csms_url: str, log_dir: Path, authorization: AuthorizationList | None
) -> None:
    """Fleet only, against an external CSMS. The charger-side log records every message.

    With usage, drivers present tags from our authorization list; the external CSMS decides
    whether it knows them.
    """
    with MessageLog(_log_file(log_dir, "fleet")) as log:
        logger.info("Connecting the fleet to %s (log: %s)", csms_url, log.path)
        # OCPP 1.6 §4.2: the CSMS sets the heartbeat interval in BootNotification.conf.
        logger.info("heartbeat_interval from the fleet file is not used: the CSMS sets it")
        members = build_fleet(
            fleet,
            csms_url,
            now=utc_now,
            sleep=asyncio.sleep,
            log=log,
            tags=_tags(fleet, authorization),
        )
        chargers = [member.charger for member in members]
        await _run_with_status(members, lambda: rows_from_chargers(chargers))


def _tags(fleet: Fleet, authorization: AuthorizationList | None) -> TagPool | None:
    if fleet.usage is None or authorization is None:
        return None
    return TagPool.from_authorization(authorization)


class _Plain:
    """Standard output, said not to be a terminal: the status view then prints its one
    summary line instead of redrawing the grid."""

    def __init__(self, out: TextIO) -> None:
        self._out = out

    def isatty(self) -> bool:
        return False

    def write(self, text: str) -> int:
        return self._out.write(text)

    def flush(self) -> None:
        self._out.flush()


async def _run_with_status(
    members: list[FleetMember],
    rows: Callable[[], list[ChargerRow]],
    also: list[Callable[[], Coroutine[Any, Any, None]]] | None = None,
    plain: bool = False,
) -> None:
    """`also`: more tasks to run alongside (the fault engine, the agent's console).
    Factories, so no coroutine is created unless the TaskGroup is there to await it.
    `plain`: a summary line every 10 s instead of the grid."""
    out: Any = _Plain(sys.stdout) if plain else sys.stdout
    refresh = 10.0 if plain else 1.0
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(run_fleet(members, asyncio.sleep))
        tasks.create_task(show_status(rows, utc_now, asyncio.sleep, out, refresh))
        for one_more in also or []:
            tasks.create_task(one_more())


def _agent_options(args: argparse.Namespace, model: ModelClient | None) -> AgentOptions | None:
    """The agent's options, checked. A real model needs its API key: asked for here, only
    when the agent is, so a run without --agent never looks for one."""
    if not args.agent:
        return None
    if args.csms_url:
        sys.exit("--agent needs the embedded CSMS: it cannot be used with --csms-url")
    if args.approver == "simulated" and args.scenario is None:
        sys.exit("--approver simulated needs a --scenario: it answers from its ground truth")
    if model is None:
        try:
            model = AnthropicModel(args.model, key_from_environment())
        except MissingKeyError as error:
            sys.exit(f"--agent: {error}")
    return AgentOptions(model, args.approver, _THRESHOLDS[args.thresholds](), args.runbooks)


def main(argv: list[str] | None = None, model: ModelClient | None = None) -> None:
    """`model`: the agent's model, when not Claude through the API (tests pass a scripted
    one, so they need neither a key nor the network)."""
    args = parse_args(argv)
    agent = _agent_options(args, model)
    # A redrawn grid and log lines on the same terminal would garble each other: with the
    # grid on screen, only warnings are logged.
    level = logging.WARNING if sys.stdout.isatty() else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # The ocpp library logs every frame at INFO; the JSONL log already records them.
    logging.getLogger("ocpp").setLevel(logging.WARNING)
    # websockets logs every connection open/close at INFO: 50 lines per fleet start.
    logging.getLogger("websockets").setLevel(logging.WARNING)
    scenario = None
    if args.scenario is not None:
        if args.csms_url:
            # The evaluation reads the embedded CSMS's registry and log.
            sys.exit("--scenario needs the embedded CSMS: it cannot be used with --csms-url")
        try:
            scenario = load_scenario(args.scenario)
        except ScenarioFileError as error:
            sys.exit(f"Invalid scenario file:\n{error}")
        if scenario.scenario.injections:
            # Scored with what the model was sent: only a virtual run keeps its transcript.
            sys.exit("a scenario with injections runs with python -m ocpp_ops.eval.run")
        fleet = scenario.fleet
        logger.info("Scenario %s: %d faults", scenario.scenario.name, len(scenario.scenario.faults))
    else:
        try:
            fleet = load_fleet(args.fleet)
        except FleetFileError as error:
            sys.exit(f"Invalid fleet file:\n{error}")
    logger.info("Fleet: %d chargers, seed %d", len(fleet.chargers()), fleet.seed)
    authorization = None
    # Needed by the embedded CSMS, and by drivers (usage) in both modes.
    if not args.csms_url or fleet.usage is not None:
        try:
            authorization = load_authorization_list(args.id_tags)
            if fleet.usage is not None:
                TagPool.from_authorization(authorization)  # fails early if unusable
        except (AuthorizationFileError, ValueError) as error:
            sys.exit(f"Invalid authorization file:\n{error}")
    if args.csms_url:
        run = run_external(fleet, args.csms_url, args.log_dir, authorization)
    else:
        assert authorization is not None
        run = run_embedded(
            fleet,
            args.port,
            args.log_dir,
            authorization,
            scenario=scenario,
            ground_truth_dir=args.ground_truth_dir,
            agent=agent,
        )
    try:
        asyncio.run(_for_at_most(run, args.duration))
    except KeyboardInterrupt:
        pass
    # Cleanup already happened inside run_*(); see run_embedded's docstring. Printed, not
    # logged: with the grid on, INFO logging is off.
    print("Fleet stopped", file=sys.stderr)


async def _for_at_most(run: Coroutine[Any, Any, None], duration: float | None) -> None:
    """Run until cancelled (Ctrl+C), or for `duration` seconds. The end of the duration
    cancels `run` exactly as Ctrl+C does, so the cleanup (and a scenario's result file) is
    the same."""
    if duration is None:
        await run
        return
    deadline = asyncio.timeout(duration)
    try:
        async with deadline:
            await run
    except TimeoutError:
        if not deadline.expired():
            raise  # a TimeoutError from inside the run, not our deadline


if __name__ == "__main__":
    main()
