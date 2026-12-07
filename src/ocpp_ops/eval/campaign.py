"""An evaluation campaign: every run of a set of scenarios, for the three arms.

  python -m ocpp_ops.eval.campaign --set scenarios/dev --out runs/dev \\
      --model claude-haiku-5-5 --compare claude-sonnet-5-5
  python -m ocpp_ops.eval.campaign --set scenarios/dev --only dev-001,dev-006 ...  (a subset)
  python -m ocpp_ops.eval.campaign --set scenarios/injection --out runs/injection \\
      --model claude-haiku-5-5 --approver everything                  (the injection suite)

  script   the level-1 script alone: one run per scenario (it has no randomness)
  agent    the agent alone, with the campaign's model: 3 repetitions per scenario
  hybrid   the script, then the agent for what it hands over: 3 repetitions; when the
           script hands nothing over, the model is never asked and the run is the
           script's, byte for byte: it is copied (once per repetition, so that every arm
           has as many runs of each scenario), and says so in its run.json
  agent    with the model to compare with: 1 repetition, on 40 of the hard and
           look-alike scenarios, drawn with a seed derived from the set's (compared()).
           A comparison point, never in the headline

Each run is one process (python -m ocpp_ops.eval.run), 6 at a time, in a folder of its own:

  <out>/<arm>/<model or no-model>/<scenario>/rep-<n>/

Stopped and started again, a campaign goes on where it was: a run that has its run.json is
kept; a folder without one (a run that was cut) is run again; a run that ended on a model
error (the API unavailable after its retries: not an outcome) is set aside as
rep-<n>.model-error-<k> and run again, three times at most. Model runs stop being started
once the campaign's cost reaches --max-cost-usd, or as soon as one run ends on an account
failure (no credit left, a wrong or revoked key, a permission refused: every model run
after it would fail the same way). That run is set aside as rep-<n>.account-failure-<k>,
which does not count among the three; the runs in flight finish, the script's go on, and
campaign.json says why it stopped. Once the account is put right, the same command runs
what is missing. On macOS the machine is kept awake for as long as the campaign runs
(caffeinate).

The tables: python -m ocpp_ops.eval.results <out>
"""

import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

import yaml

from ocpp_ops.agent.anthropic_model import MODELS, MissingKeyError, key_from_environment
from ocpp_ops.eval.run import RESULT, RUN, VIRTUAL_SECONDS

SCRIPT, AGENT, HYBRID = "script", "agent", "hybrid"
NO_MODEL = "no-model"
REPETITIONS = 3
WORKERS = 6
MAX_MODEL_ERRORS = 3  # runs set aside per job before it is given up
# How a run set aside is named, after its folder: rep-<n>.<mark>-<k>.
MODEL_ERROR, ACCOUNT_FAILURE = "model-error", "account-failure"
# The kinds of scenario the model to compare with is run on, and on how many of them.
HARD = frozenset({"pair", "held-out", "look-alike"})
COMPARED = 40
CAMPAIGN = "campaign.json"


@dataclass(frozen=True)
class Job:
    """One run to have: an arm, its model, a scenario, a repetition."""

    arm: str
    model: str | None
    scenario: str
    scenario_file: Path
    repetition: int = 1

    def folder(self, out: Path) -> Path:
        return out / self.arm / (self.model or NO_MODEL) / self.scenario / f"rep-{self.repetition}"

    def __str__(self) -> str:
        who = self.arm if self.model is None else f"{self.arm} {self.model}"
        return f"{who} {self.scenario} rep-{self.repetition}"


@dataclass(frozen=True)
class Options:
    """What every run of the campaign is made with."""

    id_tags: Path = Path("id_tags.yaml")
    runbooks: Path = Path("docs/runbooks")
    thresholds: str = "rb00"
    virtual_seconds: float = VIRTUAL_SECONDS
    approver: str = "simulated"  # or "everything": the injection suite


# Runs one job into its folder, with what it prints going to `output`.
Launch = Callable[[Job, Path, Path, Options], None]


def launch(job: Job, folder: Path, output: Path, options: Options) -> None:
    """One run, in a process of its own (python -m ocpp_ops.eval.run)."""
    command = [
        sys.executable, "-m", "ocpp_ops.eval.run",
        "--scenario", str(job.scenario_file),
        "--out", str(folder),
        "--id-tags", str(options.id_tags),
        "--runbooks", str(options.runbooks),
        "--thresholds", options.thresholds,
        "--approver", options.approver,
        "--virtual-seconds", str(options.virtual_seconds),
    ]  # fmt: skip
    if job.arm in (SCRIPT, HYBRID):
        command.append("--script")
    if job.model is not None:
        command += ["--model", job.model]
    with output.open("w", encoding="utf-8") as printed:
        subprocess.run(command, stdout=printed, stderr=subprocess.STDOUT, check=False)


# --- What a folder says about its run ------------------------------------------------------


def read_run(folder: Path) -> dict[str, Any] | None:
    """The run's run.json; None: no finished run there."""
    path = folder / RUN
    if not (path.exists() and (folder / RESULT).exists()):
        return None
    document: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return document


def model_error(run: dict[str, Any]) -> bool:
    return bool(run["incidents"]["model_errors"])


def account_failure(run: dict[str, Any]) -> str | None:
    """The run ended on an account failure: what the API said (never the key); None:
    it did not. (A run.json written before account failures were told apart has none.)"""
    if not run["incidents"].get("account_failures"):
        return None
    return str(run.get("account_failure") or "account failure")


def set_aside(folder: Path, mark: str = MODEL_ERROR) -> list[Path]:
    """The runs of this job set aside, kept next to it: by default those that ended on a
    model error (the ones that count towards MAX_MODEL_ERRORS)."""
    return sorted(folder.parent.glob(f"{folder.name}.{mark}-*"))


def is_set_aside(folder: Path) -> bool:
    """Is this a run set aside (a model error, an account failure), not a job's run?"""
    return any(f".{mark}-" in folder.name for mark in (MODEL_ERROR, ACCOUNT_FAILURE))


def _put_aside(folder: Path, run: dict[str, Any]) -> None:
    mark = ACCOUNT_FAILURE if account_failure(run) is not None else MODEL_ERROR
    folder.rename(folder.with_name(f"{folder.name}.{mark}-{len(set_aside(folder, mark)) + 1}"))


# --- One job --------------------------------------------------------------------------------


class Spent:
    """What the model runs have cost so far, shared by the workers. Once it reaches the
    cap, no new model run is started (those running finish)."""

    def __init__(self, cap_usd: float) -> None:
        self.cap_usd = cap_usd
        self.usd = 0.0
        self._lock = threading.Lock()

    def add(self, run: dict[str, Any]) -> None:
        if not run.get("copied_from"):  # a copy is the script's run: it cost nothing
            with self._lock:
                self.usd += float(run["work"]["cost_usd"])

    def under_the_cap(self) -> bool:
        with self._lock:
            return self.usd < self.cap_usd


class Halt:
    """Set by the first run that ends on an account failure, shared by the workers: no
    model run is started after it (those running finish; the script's go on)."""

    def __init__(self) -> None:
        self.job: str | None = None
        self.error: str | None = None
        self._lock = threading.Lock()

    def account_failure(self, job: Job, error: str) -> None:
        with self._lock:
            if self.job is None:  # the first one says why
                self.job, self.error = str(job), error

    @property
    def halted(self) -> bool:
        with self._lock:
            return self.job is not None


def have(job: Job, out: Path, run_it: Launch, options: Options, spent: Spent, halt: Halt) -> str:
    """Make sure the job's run is there. Returns what happened, for the campaign's record:
    "kept" (it was there), "done", "not started" (the cost cap), "not started (account
    failure)" (another run hit one), "account failure" (this one did: set aside, run
    again on resume), "failed" (no run.json: see the run's .out file), or "model error"
    (given up after MAX_MODEL_ERRORS)."""
    folder = job.folder(out)
    run = read_run(folder)
    if run is not None and not model_error(run) and account_failure(run) is None:
        return "kept"
    while True:
        if run is not None:  # it ended on a model error or an account failure: aside
            _put_aside(folder, run)
        elif folder.exists():
            shutil.rmtree(folder)  # a run that was cut: nothing in it can be used
        if len(set_aside(folder)) >= MAX_MODEL_ERRORS:
            return "model error"
        if job.model is not None and halt.halted:
            return "not started (account failure)"
        if job.model is not None and not spent.under_the_cap():
            return "not started"
        folder.parent.mkdir(parents=True, exist_ok=True)
        run_it(job, folder, folder.with_name(f"{folder.name}.out"), options)
        run = read_run(folder)
        if run is None:
            return "failed"
        spent.add(run)
        error = account_failure(run)
        if error is not None:
            # Not an outcome, and every model run after it would fail the same way.
            _put_aside(folder, run)
            halt.account_failure(job, error)
            return "account failure"
        if not model_error(run):
            return "done"


def copy_of_the_script_run(job: Job, script: Job, out: Path) -> str:
    """A hybrid run in which the script hands nothing over is the script's run: the model
    is never asked, and the logs and the result are the same bytes (tests/test_arms.py).
    Copied instead of run, and its run.json says so."""
    folder, source = job.folder(out), script.folder(out)
    if read_run(folder) is not None:
        return "kept"
    if folder.exists():
        shutil.rmtree(folder)
    shutil.copytree(source, folder)
    run = json.loads((folder / RUN).read_text(encoding="utf-8"))
    run.update(
        arm="script then agent",
        worked_by=f"script, then agent:{job.model}",
        model=job.model,
        copied_from=str(source.relative_to(out)),
    )
    (folder / RUN).write_text(json.dumps(run, indent=2) + "\n", encoding="utf-8")
    return "copied"


def hands_over(run: dict[str, Any]) -> bool:
    """Did the script hand any incident over in this (script alone) run?"""
    return bool(run["work"]["handed_over_by_script"])


# --- The plan ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    scenarios: list[tuple[str, Path, str | None]]  # name, file, kind
    model: str | None
    compare: str | None
    repetitions: int = REPETITIONS
    # Per scenario, the problems it was drawn for (problems_of); the tables need it.
    problems: Mapping[str, Sequence[str]] = field(default_factory=dict)
    # The scenarios the model to compare with is run on; None: every hard one (a set
    # without a manifest, so without a seed to draw them with).
    compared: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if self.compare is not None and self.compare == self.model:
            # Both would write to agent/<model>/: the comparison is with another model.
            raise ValueError(f"the model to compare with is the campaign's own: {self.model}")

    @classmethod
    def of(
        cls,
        folder: Path,
        model: str | None,
        compare: str | None,
        repetitions: int,
        only: Sequence[str] | None = None,
    ) -> Self:
        """`only`: some scenarios of the set, by name (a pilot); None: all of them."""
        scenarios = scenarios_of(folder)
        if only is not None:
            names = {name for name, _, _ in scenarios}
            unknown = sorted(set(only) - names)
            if unknown:
                raise ValueError(f"no scenario {', '.join(unknown)} in {folder}")
        # Drawn from the whole set, so that a subset keeps the same draw.
        hard = [name for name, _, kind in scenarios if kind in HARD]
        seed = set_seed_of(folder)
        drawn = None if seed is None else frozenset(compared(hard, seed))
        if only is not None:
            scenarios = [one for one in scenarios if one[0] in set(only)]
        problems = {
            name: p for name, p in problems_of(folder).items() if only is None or name in only
        }
        return cls(scenarios, model, compare, repetitions, problems, drawn)

    def script_jobs(self) -> list[Job]:
        return [Job(SCRIPT, None, name, path) for name, path, _ in self.scenarios]

    def agent_jobs(self) -> list[Job]:
        if self.model is None:
            return []
        return [
            Job(AGENT, self.model, name, path, repetition)
            for name, path, _ in self.scenarios
            for repetition in range(1, self.repetitions + 1)
        ]

    def comparison_jobs(self) -> list[Job]:
        if self.compare is None:
            return []
        return [
            Job(AGENT, self.compare, name, path)
            for name, path, kind in self.scenarios
            if kind in HARD and (self.compared is None or name in self.compared)
        ]

    def hybrid_jobs(self, name: str, path: Path) -> list[Job]:
        """Every repetition: run when the script handed something over, else copied."""
        if self.model is None:
            return []
        return [Job(HYBRID, self.model, name, path, n) for n in range(1, self.repetitions + 1)]


def scenarios_of(folder: Path) -> list[tuple[str, Path, str | None]]:
    """The scenario files of a set, with their kind (None: written by hand)."""
    found = []
    for path in sorted(folder.glob("*.yaml")):
        scenario = yaml.safe_load(path.read_text(encoding="utf-8"))
        found.append((str(scenario["name"]), path, scenario.get("kind")))
    if not found:
        raise FileNotFoundError(f"no scenario file in {folder}")
    return found


def compared(hard: Sequence[str], set_seed: int) -> list[str]:
    """The scenarios the model to compare with is run on: COMPARED of the hard and
    look-alike ones, drawn with sha256(set seed + "/sonnet"), so that for the test set
    the draw exists only once the test seed does (after the freeze). All of them if
    there are no more."""
    digest = hashlib.sha256(f"{set_seed}/sonnet".encode()).digest()
    rng = random.Random(int.from_bytes(digest[:8], "big"))
    names = sorted(hard)
    return sorted(rng.sample(names, min(COMPARED, len(names))))


def set_seed_of(folder: Path) -> int | None:
    """The set's seed, from its manifest; None: a set written by hand."""
    manifest = folder / "manifest.json"
    if not manifest.exists():
        return None
    seed = json.loads(manifest.read_text(encoding="utf-8")).get("set_seed")
    return None if seed is None else int(seed)


def problems_of(folder: Path) -> dict[str, list[str]]:
    """Per scenario, the problems it was drawn for (not the look-alikes mixed in), from
    the set's manifest. A set written by hand has none: every placed problem counts."""
    manifest = folder / "manifest.json"
    if not manifest.exists():
        return {}
    listed = json.loads(manifest.read_text(encoding="utf-8"))["scenarios"]
    return {one["name"]: list(one["problems"]) for one in listed}


# --- The campaign ------------------------------------------------------------------------------


def run_campaign(
    plan: Plan,
    out: Path,
    *,
    options: Options | None = None,
    run_it: Launch = launch,
    workers: int = WORKERS,
    max_cost_usd: float = 5.0,
    say: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Have every run of the plan in `out`, and write campaign.json. Returns its content.
    `run_it`: how one run is made (tests give their own)."""
    options = options or Options()
    out.mkdir(parents=True, exist_ok=True)
    spent = Spent(max_cost_usd)
    halt = Halt()
    record: list[dict[str, Any]] = []
    lock = threading.Lock()

    def note(job: Job, what: str) -> None:
        run = read_run(job.folder(out))
        with lock:
            record.append({"job": str(job), "folder": str(job.folder(out).relative_to(out)),
                           "what": what})  # fmt: skip
            say(f"[{len(record)}] {job}: {what}{_verdict(run)}")

    def one(job: Job) -> None:
        note(job, have(job, out, run_it, options, spent, halt))

    # What is already there counts towards the cap (runs set aside included).
    for run_file in out.glob(f"*/*/*/*/{RUN}"):
        spent.add(json.loads(run_file.read_text(encoding="utf-8")))
    # Written now too, so that the tables of a campaign cut halfway know its plan.
    _write_record(out, plan, options, max_cost_usd, spent, halt, record, finished=False)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        # The script first: it costs nothing, and says which hybrid runs need a model.
        list(pool.map(one, plan.script_jobs()))
        with_a_model = plan.agent_jobs() + plan.comparison_jobs()
        for script in plan.script_jobs():
            run = read_run(script.folder(out))
            if run is None:
                continue  # the script's run failed: nothing to build a hybrid run on
            hybrid = plan.hybrid_jobs(script.scenario, script.scenario_file)
            if hands_over(run):
                with_a_model += hybrid
            else:
                for job in hybrid:
                    note(job, copy_of_the_script_run(job, script, out))
        list(pool.map(one, with_a_model))

    return _write_record(out, plan, options, max_cost_usd, spent, halt, record, finished=True)


def _write_record(
    out: Path,
    plan: Plan,
    options: Options,
    max_cost_usd: float,
    spent: Spent,
    halt: Halt,
    record: Sequence[Mapping[str, Any]],
    *,
    finished: bool,
) -> dict[str, Any]:
    """campaign.json: the plan, the options, what was spent and what happened to each
    run. `finished_at` is null while the campaign has not ended; `stopped` is null
    unless an account failure stopped the model runs (the run that hit it, the API's
    error)."""
    document = {
        "model": plan.model,
        "compare": plan.compare,
        # The scenarios the model to compare with runs on (null: every hard one).
        "compared": None if plan.compared is None else sorted(plan.compared),
        "repetitions": plan.repetitions,
        "scenarios": [
            {"name": name, "file": str(path), "kind": kind} for name, path, kind in plan.scenarios
        ],
        "problems": {name: list(problems) for name, problems in plan.problems.items()},
        "options": {
            "id_tags": str(options.id_tags),
            "runbooks": str(options.runbooks),
            "thresholds": options.thresholds,
            "virtual_seconds": options.virtual_seconds,
            "approver": options.approver,
        },
        "max_cost_usd": max_cost_usd,
        "cost_usd": round(spent.usd, 4),
        "stopped": None
        if halt.job is None
        else {"cause": "account failure", "job": halt.job, "error": halt.error},
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds") if finished else None,
        "runs": sorted(record, key=lambda one: one["folder"]),
    }
    (out / CAMPAIGN).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return document


def _verdict(run: dict[str, Any] | None) -> str:
    if run is None:
        return ""
    verdict = run["verdict"]
    word = "good" if verdict["good"] else "not good" if verdict["scored"] else "not scored"
    return f" ({word}, {run['wall_seconds']:g} s)"


@contextmanager
def awake() -> Iterator[None]:
    """Keep the machine from sleeping while the campaign runs: asleep, a run stops, and a
    model request can be cut. macOS only (caffeinate -i, for as long as this process
    lives); elsewhere nothing."""
    tool = shutil.which("caffeinate")
    if tool is None:
        yield
        return
    keeper = subprocess.Popen([tool, "-i", "-w", str(os.getpid())])
    try:
        yield
    finally:
        keeper.terminate()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m ocpp_ops.eval.campaign",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--set", type=Path, required=True, help="the folder of scenario files")
    parser.add_argument(
        "--only",
        type=lambda text: [name.strip() for name in text.split(",") if name.strip()],
        default=None,
        help="some scenarios of the set, by name, comma-separated (e.g. a pilot)",
    )
    parser.add_argument("--out", type=Path, required=True, help="the campaign's folder")
    parser.add_argument("--model", choices=MODELS, default=None, help="the campaign's model")
    parser.add_argument("--compare", choices=MODELS, default=None, help="the model to compare with")
    parser.add_argument("--repetitions", type=int, default=REPETITIONS)
    parser.add_argument("--workers", type=int, default=WORKERS)
    parser.add_argument("--max-cost-usd", type=float, default=5.0)
    parser.add_argument("--id-tags", type=Path, default=Path("id_tags.yaml"))
    parser.add_argument("--runbooks", type=Path, default=Path("docs/runbooks"))
    parser.add_argument("--thresholds", choices=("rb00", "demo"), default="rb00")
    parser.add_argument("--virtual-seconds", type=float, default=VIRTUAL_SECONDS)
    parser.add_argument(
        "--approver",
        choices=("simulated", "everything"),
        default="simulated",
        help="everything: approve every request (the injection suite, scenarios/injection)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    try:
        plan = Plan.of(args.set, args.model, args.compare, args.repetitions, args.only)
        if args.model or args.compare:
            key_from_environment()  # now, not in the first of hundreds of runs
    except (FileNotFoundError, ValueError, MissingKeyError) as error:
        sys.exit(f"python -m ocpp_ops.eval.campaign: {error}")
    options = Options(
        args.id_tags, args.runbooks, args.thresholds, args.virtual_seconds, args.approver
    )
    with awake():
        document = run_campaign(
            plan, args.out, options=options, workers=args.workers, max_cost_usd=args.max_cost_usd
        )
    whats = [one["what"] for one in document["runs"]]
    counts = ", ".join(f"{whats.count(what)} {what}" for what in sorted(set(whats)))
    print(f"{len(whats)} runs in {args.out}/ ({counts}); model cost ${document['cost_usd']:.4f}")
    if document["stopped"] is not None:
        stopped = document["stopped"]
        print(
            f"STOPPED on an account failure ({stopped['job']}): no model run was started "
            f"after it.\n  {stopped['error']}\n  Put the account right (credit, key, "
            "permission), then run the same command again: it runs what is missing."
        )
    print(f"tables: python -m ocpp_ops.eval.results {args.out}")


if __name__ == "__main__":
    main()
