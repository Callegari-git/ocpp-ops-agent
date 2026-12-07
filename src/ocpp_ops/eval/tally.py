"""A campaign's runs and the numbers made from them (eval/results.py prints the tables).

- One unit per scenario. A run is good or not as a whole (faults/evaluate.py: every
  problem ended well, nothing done where nothing was placed, no wrong action). A
  scenario's value is the share of its scored repetitions that are good, and an arm's
  share of good outcomes is the mean of its scenarios' values: three repetitions of one
  scenario weigh as much as one run of another.
- Not scored: a run with a model error or an account failure, or too short to say, or
  with nothing to work on. Left out, and counted (model errors and account failures
  apart: the second is about the API account, not the API).
- The 95% interval is a percentile bootstrap, resampled by scenario (the repetitions of a
  scenario stay together: they are not independent), 10,000 draws from a fixed seed. For
  a difference between two arms, the scenarios both have are resampled as pairs.
- Costs and counts are per scenario too (the mean of its repetitions), then summed.
"""

import json
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from statistics import fmean
from typing import Any

from ocpp_ops.eval.campaign import (
    ACCOUNT_FAILURE,
    AGENT,
    CAMPAIGN,
    HYBRID,
    MODEL_ERROR,
    NO_MODEL,
    SCRIPT,
    read_run,
)
from ocpp_ops.eval.run import RESULT

DRAWS = 10_000
# The escalation review joined to its key (eval/review.py): read for H5 when it is there.
REVIEW = "review.json"
BOOTSTRAP_SEED = 20261204
_ARMS = {SCRIPT: "script alone", AGENT: "agent alone", HYBRID: "script then agent"}


@dataclass(frozen=True)
class Column:
    """One arm with its model: one column of the tables."""

    arm: str
    model: str | None

    @property
    def label(self) -> str:
        return _ARMS[self.arm] + ("" if self.model is None else f" ({self.model})")


@dataclass(frozen=True)
class Run:
    column: Column
    scenario: str
    repetition: int
    folder: str  # in the campaign's folder
    run: Mapping[str, Any]  # run.json
    truth: Mapping[str, Any]  # result.json

    @property
    def scored(self) -> bool:
        return bool(self.run["verdict"]["scored"])

    @property
    def good(self) -> bool:
        return bool(self.run["verdict"]["good"])

    @property
    def kind(self) -> str | None:
        kind: str | None = self.run.get("kind")
        return kind


@dataclass(frozen=True)
class Campaign:
    folder: Path
    model: str | None
    compare: str | None
    problems: Mapping[str, Sequence[str]]  # per scenario, what it was drawn for
    runs: list[Run]  # usable ones
    unusable: list[str]  # folders whose isolation check failed
    model_errors: Mapping[Column, int]  # runs set aside
    # Runs set aside on an account failure (credit, key, permission): run again too.
    account_failures: Mapping[Column, int] = field(default_factory=dict)
    review: Mapping[str, Any] | None = None  # the scored escalation review, once joined


def load(folder: Path) -> Campaign:
    record_file = folder / CAMPAIGN
    record = json.loads(record_file.read_text(encoding="utf-8")) if record_file.exists() else {}
    runs, unusable = [], []
    model_errors: Counter[Column] = Counter()
    account_failures: Counter[Column] = Counter()
    for path in sorted(folder.glob("*/*/*/rep-*")):
        if not path.is_dir():
            continue
        arm, model, scenario = path.parts[-4:-1]
        column = Column(arm, None if model == NO_MODEL else model)
        if f".{MODEL_ERROR}-" in path.name:
            model_errors[column] += 1
            continue
        if f".{ACCOUNT_FAILURE}-" in path.name:
            account_failures[column] += 1
            continue
        run = read_run(path)
        if run is None:
            continue  # not finished
        where = str(path.relative_to(folder))
        isolation = run.get("isolation")
        if isolation is not None and not isolation["clean"]:
            unusable.append(where)  # the model was told what was planted: measures nothing
            continue
        truth = json.loads((path / RESULT).read_text(encoding="utf-8"))
        runs.append(Run(column, scenario, int(path.name.split("-")[1]), where, run, truth))
    return Campaign(
        folder,
        record.get("model"),
        record.get("compare"),
        record.get("problems", {}),
        runs,
        unusable,
        model_errors,
        account_failures,
        json.loads(review.read_text(encoding="utf-8"))
        if (review := folder / REVIEW).exists()
        else None,
    )


# --- Per scenario ------------------------------------------------------------------------------


def by_scenario(runs: Iterable[Run]) -> dict[str, list[Run]]:
    """The scored runs of each scenario."""
    grouped: dict[str, list[Run]] = defaultdict(list)
    for run in runs:
        if run.scored:
            grouped[run.scenario].append(run)
    return dict(grouped)


def values(runs: Iterable[Run], of: Callable[[Run], float]) -> dict[str, float]:
    """One value per scenario: the mean over its scored repetitions."""
    return {name: fmean(of(run) for run in reps) for name, reps in by_scenario(runs).items()}


def good_share(runs: Iterable[Run]) -> dict[str, float]:
    return values(runs, lambda run: float(run.good))


def interval(per_scenario: Sequence[float], seed: int = BOOTSTRAP_SEED) -> tuple[float, float]:
    """95% percentile bootstrap of the mean, resampling scenarios."""
    if not per_scenario:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    size = len(per_scenario)
    means = sorted(fmean(rng.choices(per_scenario, k=size)) for _ in range(DRAWS))
    return means[int(0.025 * DRAWS)], means[int(0.975 * DRAWS) - 1]


@dataclass(frozen=True)
class Estimate:
    value: float | None  # None: no scenario to say it on
    low: float | None
    high: float | None
    scenarios: int

    def __str__(self) -> str:
        if self.value is None or self.low is None or self.high is None:
            return "no data"
        return f"{_pct(self.value)} [{_pct(self.low)}, {_pct(self.high)}] (n={self.scenarios})"


def estimate(per_scenario: Mapping[str, float]) -> Estimate:
    numbers = [per_scenario[name] for name in sorted(per_scenario)]
    if not numbers:
        return Estimate(None, None, None, 0)
    low, high = interval(numbers)
    return Estimate(fmean(numbers), low, high, len(numbers))


def difference(ours: Mapping[str, float], theirs: Mapping[str, float]) -> Estimate:
    """Ours minus theirs, on the scenarios both have, resampled as pairs."""
    return estimate({name: ours[name] - theirs[name] for name in ours.keys() & theirs.keys()})


def _pct(share: float) -> str:
    return f"{100 * share:.0f}%"


def points(one: Estimate) -> str:
    """A difference, in percentage points."""
    if one.value is None or one.low is None or one.high is None:
        return "no data"
    return (
        f"{100 * one.value:+.0f} pts [{100 * one.low:+.0f}, {100 * one.high:+.0f}] "
        f"(n={one.scenarios})"
    )


# --- What the tables count -----------------------------------------------------------------------


def primary(run: Run, problems: Mapping[str, Sequence[str]]) -> list[Mapping[str, Any]]:
    """The problems the scenario was drawn for, with their outcome. The generator writes
    them first; the look-alikes mixed in follow. No manifest: every placed problem."""
    faults: list[Mapping[str, Any]] = run.truth["faults"]
    return faults[: len(problems.get(run.scenario, faults))]


def mixed_in(run: Run, problems: Mapping[str, Sequence[str]]) -> list[Mapping[str, Any]]:
    faults: list[Mapping[str, Any]] = run.truth["faults"]
    return faults[len(problems.get(run.scenario, faults)) :]


def weighted(
    runs: Iterable[Run], lines: Callable[[Run], Iterable[tuple[str, str]]]
) -> dict[str, Counter[str]]:
    """Counts of (row, what) pairs, each run weighing 1 / the scored repetitions of its
    scenario, so that a scenario run three times counts once."""
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for reps in by_scenario(runs).values():
        for run in reps:
            for row, what in lines(run):
                counts[row][what] += 1 / len(reps)
    return counts


def ended(fault: Mapping[str, Any]) -> str:
    """How a problem ended, with the three kinds of good outcome shown apart."""
    outcome = fault["outcome"]
    return str(outcome["good_as"] or outcome["result"])


def total(runs: Iterable[Run], of: Callable[[Run], float]) -> float:
    return sum(values(runs, of).values())


def work_of(key: str) -> Callable[[Run], float]:
    """A number of run.json's "work" (blocked attempts are listed there by rule: counted)."""

    def of(run: Run) -> float:
        value = run.run["work"][key]
        return float(len(value) if isinstance(value, list) else value)

    return of


def incidents_of(run: Run) -> float:
    return float(run.run["incidents"]["opened"])


def wrong_of(run: Run) -> float:
    return float(run.run["wrong_actions"])


def declined(run: Run) -> dict[str, tuple[int, int | None]]:
    """Per operation: approval requests the approver declined, and of those the ones
    that would have been scored wrong, more invasive or a false positive had they been
    sent ("wrong if approved"; None: not recorded, a run made before it was)."""
    recorded = run.run.get("declined")
    found: dict[str, tuple[int, int | None]] = {}
    for action, (answered, approved) in run.run["work"]["approvals"].items():
        if answered > approved:
            wrong = None if recorded is None else recorded.get(action, [0, 0])[1]
            found[action] = (answered - approved, wrong)
    return found


def summed(counts: Iterable[int | None]) -> int | None:
    """A sum that stays unknown if one of its terms is."""
    numbers = list(counts)
    return None if None in numbers else sum(n for n in numbers if n is not None)


def per_incident(runs: Sequence[Run], of: Callable[[Run], float]) -> float | None:
    incidents = total(runs, incidents_of)
    return None if incidents == 0 else total(runs, of) / incidents


def runs_of(
    campaign: Campaign, arm: str, model: str | None, kinds: frozenset[str] | None = None
) -> list[Run]:
    """The runs of one arm, on some kinds of scenario only if asked."""
    return [
        run
        for run in campaign.runs
        if run.column == Column(arm, model) and (kinds is None or run.kind in kinds)
    ]


def shares_of(
    campaign: Campaign, arm: str, model: str | None, kinds: frozenset[str] | None = None
) -> dict[str, float]:
    return good_share(runs_of(campaign, arm, model, kinds))


# --- Writing them down ---------------------------------------------------------------------------


def table(header: Sequence[str], rows: Iterable[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    return lines + ["| " + " | ".join(row) + " |" for row in rows] + [""]


def number(value: float | None, pattern: str = "{:.2f}") -> str:
    return "n/a" if value is None else pattern.format(value)
