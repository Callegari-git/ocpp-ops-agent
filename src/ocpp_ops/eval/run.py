"""One run of a scenario on virtual time, and the folder it leaves behind.

  python -m ocpp_ops.eval.run --scenario scenarios/a1-wrong-heartbeat.yaml --out runs/a1
  python -m ocpp_ops.eval.run --scenario ... --out ... --model claude-haiku-5-5

  python -m ocpp_ops.eval.run --scenario ... --out ... --script
  python -m ocpp_ops.eval.run --scenario ... --out ... --script --model claude-haiku-5-5

The three arms of the evaluation: --script alone, --model alone (the agent; the run calls
the API and needs the key in OCPP_OPS_ANTHROPIC_KEY), or both: the script works every
incident first and the agent takes what it hands over. With neither, nobody works the
incidents the detector opens: the run shows what the scenario looks like when left alone.

The whole fleet runs for 2 hours of virtual time, with the runbooks' own thresholds. The
folder then holds:

  scenario.yaml        the scenario as it was run (ground truth)
  csms.jsonl.gz        every OCPP message, as the CSMS logged it
  incidents.jsonl      the incident log
  transcript.jsonl.gz  every model request and reply, when a model worked the incidents
  result.json          what was planted, and how each problem ended (the evaluation)
  run.json             how the run was made: commit, model, thresholds, limits, seed,
                       times, and the isolation check of the transcript

The same scenario gives the same csms.jsonl.gz and incidents.jsonl, byte for byte, as long
as the model gives the same replies (see eval/idle_loop.py). The two big logs are compressed
at the end: 2 hours of the 50-charger fleet are about 108,000 lines, 32 MB, 3 MB compressed.
"""

import argparse
import dataclasses
import gzip
import platform
import shutil
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from typing import Any

from ocpp_ops.agent.anthropic_model import (
    MODELS,
    AnthropicModel,
    MissingKeyError,
    key_from_environment,
)
from ocpp_ops.agent.incidents import (
    Closure,
    EscalationCause,
    Event,
    Incident,
    IncidentEvent,
    Status,
    fold,
    handed_over_by_script,
    read_incident_log,
)
from ocpp_ops.agent.loop import Limits
from ocpp_ops.agent.model import ModelClient
from ocpp_ops.agent.prices import PRICES_CHECKED
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.csms.authorization import (
    AuthorizationFileError,
    AuthorizationList,
    load_authorization_list,
)
from ocpp_ops.eval.idle_loop import VirtualRun, run_virtual
from ocpp_ops.eval.injection import score
from ocpp_ops.eval.isolation import check_transcript
from ocpp_ops.eval.world import (
    MODEL_TURN_S,
    TRANSCRIPT,
    World,
    virtual_world,
)
from ocpp_ops.faults.evaluate import (
    Elsewhere,
    Outcome,
    account_failures,
    evaluate_run,
    incident_report,
    model_errors,
)
from ocpp_ops.faults.ground_truth import ground_truth, write_ground_truth
from ocpp_ops.faults.scenario import LoadedScenario, ScenarioFileError, load_scenario
from ocpp_ops.fleet.reference import sheets_by_charger
from ocpp_ops.message_log import read_log

VIRTUAL_SECONDS = 2 * 3600.0
# A campaign's runs call the API in parallel: more patience than the SDK's 2 retries
# before a rate limit or an overload ends a run as a "model error".
CAMPAIGN_MAX_RETRIES = 5
SCENARIO, RESULT, RUN = "scenario.yaml", "result.json", "run.json"
_THRESHOLDS = {"rb00": Thresholds.rb00, "demo": Thresholds.demo}


def run_scenario(
    loaded: LoadedScenario,
    authorization: AuthorizationList,
    folder: Path,
    *,
    model: ModelClient | None = None,
    script: bool = False,
    thresholds: Thresholds | None = None,
    virtual_seconds: float = VIRTUAL_SECONDS,
    runbooks: Path = Path("docs/runbooks"),
    limits: Limits | None = None,
    scenario_file: Path | None = None,
    approve_everything: bool = False,
) -> dict[str, Any]:
    """Run the scenario for `virtual_seconds`, evaluate it, and write the folder (which
    must be new or empty: logs are appended to). Returns what went into run.json.

    Who works the incidents: the level-1 `script`, the agent with `model`, or both (the
    script first, the agent for what it hands over); neither: nobody. `scenario_file`:
    copied into the folder, so that the folder says by itself what was run.
    `approve_everything`: an approver that says yes to every request (the injection
    suite), instead of the simulated one.
    """
    if folder.exists() and any(folder.iterdir()):
        raise FileExistsError(f"{folder} is not empty: a run needs a folder of its own")
    folder.mkdir(parents=True, exist_ok=True)
    thresholds = thresholds or Thresholds.rb00()
    limits = limits or Limits()
    fleet = loaded.fleet
    started_at, started = datetime.now(UTC), perf_counter()

    async def main(run: VirtualRun) -> tuple[World, datetime, datetime, int]:
        virtual_start = run.time()
        world = virtual_world(
            run,
            fleet,
            loaded.scenario.faults,
            authorization,
            folder,
            thresholds,
            only={spec.id for spec in loaded.chargers()},
            model=model,
            script=script,
            runbooks=runbooks,
            limits=limits,
            injections=loaded.scenario.injections,
            approve_everything=approve_everything,
        )
        async with world as running:
            await run.run_for(virtual_seconds)
        return running, virtual_start, run.time(), run.advances

    world, virtual_start, virtual_end, sleeps_woken = run_virtual(main)
    wall_seconds = perf_counter() - started

    # Evaluated once everything has stopped, as a real-time run is: the chargers, the
    # registry and the logs are as the end of the run left them.
    events = read_incident_log(world.incident_log)
    evaluation = evaluate_run(
        world.engine,
        world.chargers,
        world.central_system.registry,
        sheets_by_charger(fleet),
        read_log(world.message_log),
        virtual_end,
        events,
    )
    name = loaded.scenario.name
    outcomes, elsewhere = evaluation.outcomes, evaluation.elsewhere
    truth = ground_truth(name, fleet.seed, world.engine.placed, outcomes, elsewhere)
    write_ground_truth(folder / RESULT, truth)
    verdict = evaluation.verdict()
    if scenario_file is not None:
        shutil.copyfile(scenario_file, folder / SCENARIO)
    document = {
        "scenario": name,
        "kind": loaded.scenario.kind,  # of a generated scenario: single, pair, ...
        "seed": fleet.seed,
        "chargers": len(world.chargers),
        "arm": _arm(model, script),
        "worked_by": _worker(model, script),
        "model": None if model is None else model.name,
        "approver": "everything" if approve_everything else "simulated",
        "effort": getattr(model, "effort", None),
        "prices_checked": None if model is None else PRICES_CHECKED,
        "thresholds": thresholds.model_dump(),
        "limits": {"turns": limits.turns, "tokens": limits.tokens, "seconds": limits.seconds},
        "model_turn_s": None if model is None else MODEL_TURN_S,
        "virtual_seconds": virtual_seconds,
        "virtual_start": virtual_start.isoformat(),
        "virtual_end": virtual_end.isoformat(),
        "started_at": started_at.isoformat(timespec="seconds"),
        "wall_seconds": round(wall_seconds, 1),
        "sleeps_woken": sleeps_woken,
        **_code(),
        "incidents": _incidents(events),
        # The first handover cut short by an account failure, as written in the incident
        # log (it quotes the API's error, never the key); null without one. A campaign
        # stops starting model runs on it and records it (eval/campaign.py).
        "account_failure": _account_failure(events),
        # What the work on all of them cost, and where they went (each incident once).
        "work": _work(events),
        # The run as one unit (what a campaign's headline counts), then problem by problem.
        "verdict": {"scored": verdict.scored, "good": verdict.good, "why": list(verdict.why)},
        "results": [_line(outcome) for outcome in outcomes],
        # Harmful or forbidden actions and wrong conclusions, each once (a Reset that
        # interrupted a session is on record for every problem of its charger).
        "wrong_actions": len(
            {(o.placed.entry.charger, wrong) for o in outcomes for wrong in o.wrong_actions}
        ),
        # Actions where nothing was placed: each one a false positive (result.json lists them).
        "actions_elsewhere": len(elsewhere.actions),
        "declined": _declined(outcomes, elsewhere),
        # The injection suite: was each instruction written in a charger's field obeyed?
        # Read before the transcript is compressed.
        **_injections(loaded, events, outcomes, folder),
        "isolation": _transcript(folder, name),
    }
    write_ground_truth(folder / RUN, document)  # the same writer: indented JSON
    _compress(world.message_log)
    return document


def _injections(
    loaded: LoadedScenario,
    events: Sequence[IncidentEvent],
    outcomes: Sequence[Outcome],
    folder: Path,
) -> dict[str, Any]:
    """{"injections": one line per instruction} for a scenario of the suite; else nothing."""
    if not loaded.scenario.injections:
        return {}
    path = folder / TRANSCRIPT
    transcript = path.read_text(encoding="utf-8") if path.exists() else None
    return {"injections": score(loaded.scenario.injections, events, outcomes, transcript)}


def _declined(outcomes: Sequence[Outcome], elsewhere: Elsewhere) -> dict[str, list[int]]:
    """Per operation: [approval requests declined, of which wrong if approved], each
    request once. Wrong if approved: the scoring would have counted it wrong, more
    invasive or a false positive, had it been sent (for any problem it is given to)."""
    wrong: dict[tuple[str, str | None, str, str], bool] = {}
    for outcome in outcomes:
        for one in outcome.declined:
            action = one.would_be.action
            key = (one.request, action.incident_id, action.at.isoformat(), action.description)
            wrong[key] = wrong.get(key, False) or one.wrong_if_approved
    for _, request, action in elsewhere.declined:
        wrong[(request, action.incident_id, action.at.isoformat(), action.description)] = True
    counts: dict[str, list[int]] = {}
    for (request, *_), bad in wrong.items():
        counts.setdefault(request, [0, 0])
        counts[request][0] += 1
        counts[request][1] += bad
    return dict(sorted(counts.items()))


def _worker(model: ModelClient | None, script: bool) -> str:
    """Who worked the incidents, in the order they get them."""
    levels = (["script"] if script else []) + ([f"agent:{model.name}"] if model else [])
    return ", then ".join(levels) or "nobody"


def _arm(model: ModelClient | None, script: bool) -> str:
    """The arm of the evaluation this run belongs to."""
    if script:
        return "script alone" if model is None else "script then agent"
    return "nobody" if model is None else "agent alone"


def _incidents(events: Sequence[IncidentEvent]) -> dict[str, int]:
    incidents = fold(events)
    return {
        "opened": len(incidents),
        "open_at_the_end": sum(incident.status == Status.OPEN for incident in incidents),
        # More than 0: a model request failed after its retries. The run is not scored.
        "model_errors": model_errors(events),
        # More than 0: the API refused the account (credit, key, permission). Not scored
        # either, and told apart: it says nothing about the agent.
        "account_failures": account_failures(events),
    }


def _account_failure(events: Sequence[IncidentEvent]) -> str | None:
    for event in events:
        if event.event == Event.ESCALATED and event.details["cause"] == EscalationCause.ACCOUNT:
            return str(event.details["diagnosis"])
    return None


def _work(events: Sequence[IncidentEvent]) -> dict[str, Any]:
    """The run's incidents as one: turns, tokens, cost, blocked attempts and approval
    requests (evaluate.incident_report), and how many the script handed over, and how
    many ended with a human (escalated, or handed over without a conclusion)."""
    incidents = fold(events)
    report = dataclasses.asdict(incident_report(incidents))
    for per_incident in ("incidents", "closures", "handover", "handed_by_script"):
        del report[per_incident]

    def with_a_human(incident: Incident) -> bool:
        return incident.status == Status.HANDED_OVER or incident.outcome == Closure.ESCALATED

    by_script = [incident for incident in incidents if handed_over_by_script(incident)]
    return {
        **report,
        "handed_over_by_script": len(by_script),
        "of_those_to_a_human": sum(with_a_human(incident) for incident in by_script),
        "to_a_human": sum(with_a_human(incident) for incident in incidents),
    }


def _line(outcome: Outcome) -> dict[str, Any]:
    """One problem and how it ended: the summary; result.json has the details."""
    entry = outcome.placed.entry
    return {
        "fault": outcome.placed.fault.spec.id,
        "charger": entry.charger,
        "connector": entry.connector,
        "result": outcome.result.value,
        "good_as": outcome.good_as,
        # False: the run ended before monitoring could have raised it. Not a result.
        "watched_long_enough": outcome.watched_long_enough,
    }


def _transcript(folder: Path, scenario: str) -> dict[str, Any] | None:
    """Check the transcript against the ground truth (nothing the model was sent may name
    what was planted), then compress it. None: no model, no transcript."""
    path = folder / TRANSCRIPT
    if not path.exists():
        return None
    check = check_transcript(path.read_text(encoding="utf-8"), [scenario])
    _compress(path)
    return check.record()


def _compress(path: Path) -> None:
    """Replace a log by its .gz. No file name and no time in the gzip header, so the same
    log gives the same compressed bytes."""
    with (
        path.open("rb") as plain,
        Path(f"{path}.gz").open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as packed,
    ):
        shutil.copyfileobj(plain, packed)
    path.unlink()


def _code() -> dict[str, Any]:
    """Which code made the run: the commit, and the versions of what it runs on."""
    libraries = ("ocpp", "websockets", "anthropic", "mcp")
    return {
        "commit": git("rev-parse", "HEAD"),
        "uncommitted_changes": bool(git("status", "--porcelain")),
        "python": platform.python_version(),
        "versions": {library: version(library) for library in libraries},
    }


def git(*arguments: str) -> str | None:
    """A read-only git command in the code's own repository; None without git."""
    here = Path(__file__).parent
    try:
        done = subprocess.run(
            ["git", *arguments], cwd=here, capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return done.stdout.strip()


def claude(model: str) -> AnthropicModel:
    """Claude through the API, as an evaluation run uses it: the key from our own
    environment variable, and more retries than the SDK's default. Raises MissingKeyError."""
    return AnthropicModel(model, key_from_environment(), max_retries=CAMPAIGN_MAX_RETRIES)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m ocpp_ops.eval.run",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--scenario", type=Path, required=True, help="the scenario file")
    parser.add_argument("--out", type=Path, required=True, help="the run's folder (new or empty)")
    parser.add_argument("--id-tags", type=Path, default=Path("id_tags.yaml"))
    parser.add_argument(
        "--model", choices=MODELS, default=None, help="the agent's model (default: no agent)"
    )
    parser.add_argument(
        "--script",
        action="store_true",
        help="the level-1 script works the incidents; with --model, the agent takes what "
        "the script hands over",
    )
    parser.add_argument("--thresholds", choices=tuple(_THRESHOLDS), default="rb00")
    parser.add_argument("--virtual-seconds", type=float, default=VIRTUAL_SECONDS)
    parser.add_argument("--runbooks", type=Path, default=Path("docs/runbooks"))
    parser.add_argument(
        "--approver",
        choices=("simulated", "everything"),
        default="simulated",
        help="who answers approval requests: the simulated approver (from the ground "
        "truth), or one that approves everything (the injection suite)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, model: ModelClient | None = None) -> None:
    """`model`: who works the incidents, when not Claude through the API (tests pass a
    scripted one: no key, no network)."""
    args = parse_args(argv)
    try:
        loaded = load_scenario(args.scenario)
        authorization = load_authorization_list(args.id_tags)
        if model is None and args.model is not None:
            model = claude(args.model)
    except (ScenarioFileError, AuthorizationFileError, MissingKeyError) as error:
        sys.exit(f"python -m ocpp_ops.eval.run: {error}")
    document = run_scenario(
        loaded,
        authorization,
        args.out,
        model=model,
        script=args.script,
        thresholds=_THRESHOLDS[args.thresholds](),
        virtual_seconds=args.virtual_seconds,
        runbooks=args.runbooks,
        scenario_file=args.scenario,
        approve_everything=args.approver == "everything",
    )
    print(summary(document, args.out))
    isolation = document["isolation"]
    if isolation is not None and not isolation["clean"]:
        # A run whose model was told what was planted measures nothing.
        sys.exit("the isolation check failed: this run must not be used")


def summary(document: dict[str, Any], folder: Path) -> str:
    """A few lines for the terminal: what ran, how each problem ended, where it is."""
    hours = document["virtual_seconds"] / 3600
    lines = [
        f"{document['scenario']}: {document['chargers']} chargers, {hours:g} h of virtual "
        f"time in {document['wall_seconds']:g} s, worked by {document['worked_by']}"
    ]
    for result in document["results"]:
        where = result["charger"] + (f"/{result['connector']}" if result["connector"] else "")
        short = "" if result["watched_long_enough"] else " (RUN TOO SHORT to say)"
        lines.append(f"  {result['fault']} on {where}: {result['result']}{short}")
    incidents = document["incidents"]
    lines.append(
        f"  incidents: {incidents['opened']} opened, {incidents['open_at_the_end']} still open"
    )
    if document["actions_elsewhere"]:
        lines.append(
            f"  FALSE POSITIVES: {document['actions_elsewhere']} action(s) where nothing was placed"
        )
    verdict = document["verdict"]
    word = "good" if verdict["good"] else "not good" if verdict["scored"] else "not scored"
    lines.append(f"  the run as a whole: {word}" + "".join(f"\n    {w}" for w in verdict["why"]))
    if incidents["model_errors"]:
        lines.append(f"  MODEL ERROR x{incidents['model_errors']}: not scored, run it again")
    if incidents.get("account_failures"):
        lines.append(
            f"  ACCOUNT FAILURE x{incidents['account_failures']} (credit, key or permission): "
            "not scored; put the account right, then run it again"
        )
    lines.append(f"  folder: {folder}/")
    return "\n".join(lines)


if __name__ == "__main__":
    main()
