"""Scenarios drawn from a seed: which problems, on which chargers, when.

  python -m ocpp_ops.eval.generator --set dev --out scenarios/dev
  python -m ocpp_ops.eval.generator --set test --seed-record test_set/drand.json --out test_set

A set has a fixed make-up (so many single problems, look-alikes, pairs...); everything
else is drawn from the set's seed and the scenario's number: the charger, the connector,
the time, the variant, and up to two normal look-alikes mixed in on other chargers.

Every scenario is then run once with nobody acting (2 virtual hours of the whole fleet),
and drawn again if it is not a fair one: a problem that was not injected, that never
showed, that monitoring did not raise in time, or that leaves too little time to be worked.
Nobody reads those runs: only "kept" or "drawn again, because..." comes out of them.

The development set uses a public seed and never the two held-out problem types. The test
set's seed comes from a randomness beacon, after the code is frozen (eval/drand.py).
"""

import argparse
import gzip
import hashlib
import json
import os
import random
import shutil
import sys
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.csms.authorization import AuthorizationList, load_authorization_list
from ocpp_ops.eval.run import RESULT, VIRTUAL_SECONDS, run_scenario
from ocpp_ops.eval.world import MESSAGE_LOG
from ocpp_ops.faults.catalog import FAULTS, Fault
from ocpp_ops.faults.scenario import load_scenario
from ocpp_ops.faults.spec import Target
from ocpp_ops.fleet.config import ChargerSpec, Fleet, load_fleet
from ocpp_ops.fleet.usage import TagPool

DEV_SEED = 20261204  # public: the development set can be generated again by anybody
HELD_OUT = ("A5", "C6")  # never in a development set
# The normal situations that look like a problem, the two monitoring raises first.
LOOK_ALIKES = ("N2", "N6", "N4", "N5", "N3", "N1")
# A silent charger hides everything else on it: never paired.
NEVER_PAIRED = frozenset({"A4", "A5"})
# Problems on one charger are due at least this far apart: one's lost answer holds the
# charger's only CALL slot for about 270 s (three attempts and their waits).
APART_S = 300
FIRST_AT_S = (120, 1200)  # when a problem is due, after its charger's first boot
# What must be left of the run once monitoring has raised a problem: the incident's 20
# minutes, and a little more for an approval and the last verification.
WORK_S = 1500
# A jammed lock is only escalated after a Reset, which waits for the charger's other
# sessions to end: there must be an opening for it soon after the symptom.
RESET_OPENING_S, OPENING_WITHIN_S = 120, 900
ATTEMPTS = 12


@dataclass(frozen=True)
class MakeUp:
    """How many scenarios of each kind a set has."""

    single: int  # one known problem; every known type at least `single // 14` times
    look_alike: int  # normal situations only
    pair: int  # two known problems on one charger
    held_out: int  # one problem of a type nobody developed against

    @property
    def total(self) -> int:
        return self.single + self.look_alike + self.pair + self.held_out


TEST = MakeUp(single=40, look_alike=10, pair=5, held_out=5)
DEV = MakeUp(single=20, look_alike=5, pair=5, held_out=0)


@dataclass(frozen=True)
class Slot:
    """One scenario of the set, before anything is drawn for it."""

    kind: str  # as Scenario.kind
    faults: tuple[str, ...]


def known() -> list[str]:
    """The problem types development may see: everything but look-alikes and held-out."""
    return [fault_id for fault_id in FAULTS if fault_id[0] != "N" and fault_id not in HELD_OUT]


def can_share_a_charger(one: str, other: str) -> bool:
    """Two problems on one charger must stay two problems for whoever scores the run."""
    first, second = FAULTS[one], FAULTS[other]
    if {one, other} & NEVER_PAIRED:
        return False
    if first.raises & second.raises:
        return False  # the same symptom twice: nothing says whose incident it is
    for wide, local in ((first, second), (second, first)):
        charger_wide_meter = wide.spec.target == Target.CHARGER and any(
            "meter" in family for family in wide.raises
        )
        if charger_wide_meter and local.plays_a_session:
            return False  # it would show on the other one's session, as the other one's
    # At most one of the two on the charger as a whole: the other needs a connector.
    return not (first.spec.target == second.spec.target == Target.CHARGER)


def slots(set_seed: int, make_up: MakeUp) -> list[Slot]:
    """The set's make-up, in an order drawn from its seed."""
    rng = random.Random(_seed(set_seed, "make-up"))
    types = known()
    singles = types * (make_up.single // len(types))
    singles += rng.sample(types, make_up.single - len(singles))
    alikes = [LOOK_ALIKES[n % len(LOOK_ALIKES)] for n in range(make_up.look_alike)]
    pairs = []
    while len(pairs) < make_up.pair:
        one, other = rng.sample(types, 2)
        if can_share_a_charger(one, other):
            pairs.append((one, other))
    if make_up.held_out and not set(HELD_OUT) <= set(FAULTS):
        raise ValueError(f"the held-out types {HELD_OUT} are not in the catalog yet")
    held = [HELD_OUT[n % len(HELD_OUT)] for n in range(make_up.held_out)]
    made = (
        [Slot("single", (fault_id,)) for fault_id in singles]
        + [Slot("look-alike", (fault_id,)) for fault_id in alikes]
        + [Slot("pair", pair) for pair in pairs]
        + [Slot("held-out", (fault_id,)) for fault_id in held]
    )
    rng.shuffle(made)
    return made


def draw(
    set_seed: int,
    index: int,
    attempt: int,
    slot: Slot,
    name: str,
    fleet: Fleet,
    fleet_path: str,
    tags: Sequence[str],
) -> dict[str, Any]:
    """One scenario, as the dictionary its file holds. The same arguments, the same
    scenario; `attempt` only changes when the previous draw was not a fair one."""
    rng = random.Random(_seed(set_seed, f"{index}/{attempt}"))
    specs = fleet.chargers()
    faults = _primary(rng, slot, specs, tags)
    taken = {entry["charger"] for entry in faults}
    for _ in range(rng.choice((0, 0, 1, 1, 2))):
        free = [spec for spec in specs if spec.id not in taken]
        alike = _entry(rng, rng.choice(LOOK_ALIKES), rng.choice(free), tags, _at(rng), set())
        faults.append(alike)
        taken.add(alike["charger"])
    return {
        "name": name,
        "seed": rng.getrandbits(32),
        "fleet": fleet_path,
        "kind": slot.kind,
        "faults": faults,
    }


def _primary(
    rng: random.Random, slot: Slot, specs: Sequence[ChargerSpec], tags: Sequence[str]
) -> list[dict[str, Any]]:
    if len(slot.faults) == 1:
        return [_entry(rng, slot.faults[0], rng.choice(specs), tags, _at(rng), set())]
    # Two problems on one charger: on two connectors if both need one.
    one, other = slot.faults
    both_on_connectors = all(FAULTS[f].spec.target == Target.CONNECTOR for f in slot.faults)
    charger = rng.choice([s for s in specs if s.connectors >= (2 if both_on_connectors else 1)])
    first_at = rng.randint(FIRST_AT_S[0], FIRST_AT_S[1] - 2 * APART_S)
    used: set[int] = set()
    first = _entry(rng, one, charger, tags, first_at, used)
    second_at = first_at + rng.randint(APART_S, 2 * APART_S)
    return [first, _entry(rng, other, charger, tags, second_at, used)]


def _at(rng: random.Random) -> int:
    return rng.randint(*FIRST_AT_S)


def _entry(
    rng: random.Random,
    fault_id: str,
    charger: ChargerSpec,
    tags: Sequence[str],
    at: int,
    used: set[int],
) -> dict[str, Any]:
    """One problem on one charger; on a connector nobody else of this scenario uses."""
    fault: type[Fault] = FAULTS[fault_id]
    entry: dict[str, Any] = {"fault": fault_id, "charger": charger.id, "at": at}
    if fault.spec.target == Target.CONNECTOR:
        connector = rng.choice([c for c in range(1, charger.connectors + 1) if c not in used])
        used.add(connector)
        entry["connector"] = connector
    if "id_tag" in fault.required_params:
        entry["params"] = {"id_tag": rng.choice(list(tags))}
    return entry


def _seed(set_seed: int, what: str) -> int:
    digest = hashlib.sha256(f"{set_seed}/scenario/{what}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


# --- Is it a fair scenario? ------------------------------------------------------------------


def unfair(scenario_file: Path, authorization: AuthorizationList, folder: Path) -> list[str]:
    """Run the scenario with nobody acting and say what is wrong with it; nothing: keep
    it. The run's folder is removed: only this answer is kept."""
    try:
        run_scenario(
            load_scenario(scenario_file),
            authorization,
            folder,
            thresholds=Thresholds.rb00(),
            virtual_seconds=VIRTUAL_SECONDS,
        )
        truth = json.loads((folder / RESULT).read_text(encoding="utf-8"))
        with gzip.open(folder / f"{MESSAGE_LOG}.gz", "rt", encoding="utf-8") as log:
            records = [json.loads(line) for line in log]
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    reasons = [reason for fault in truth["faults"] for reason in _unfair_fault(fault, records)]
    stray = truth["elsewhere"]["incidents"]["incidents"]
    if stray:
        reasons.append(f"{len(stray)} incident(s) where nothing was placed")
    return reasons


def _unfair_fault(fault: dict[str, Any], records: Sequence[dict[str, Any]]) -> list[str]:
    what = f"{fault['fault']} on {fault['charger']}"
    outcome = fault["outcome"]
    if fault["injected_at"] is None:
        return [f"{what}: not injected"]
    if fault["symptom_at"] is None:
        return [f"{what}: its symptom never showed"]
    needs = fault["observe_s"]
    if needs is None:
        if outcome["detected_after_s"] is not None:
            return [f"{what}: a normal situation for which monitoring opened an incident"]
        return []
    reasons = []
    if outcome["detected_after_s"] is None or outcome["detected_after_s"] > needs:
        seen = outcome["detected_after_s"]
        reasons.append(f"{what}: not raised within {needs} s of its symptom (raised: {seen})")
    if outcome["watched_s"] < needs + WORK_S:
        reasons.append(f"{what}: {outcome['watched_s']:.0f} s left after its symptom, too few")
    if fault["fault"] == "B4" and fault["cause"].get("unlock") == "fails":
        shown = datetime.fromisoformat(fault["symptom_at"])
        if not _opening(records, fault["charger"], shown):
            reasons.append(
                f"{what}: jammed, and no {RESET_OPENING_S} s without a session on its charger "
                f"within {OPENING_WITHIN_S} s of the symptom: its Reset could not be tried"
            )
    return reasons


def _opening(records: Sequence[dict[str, Any]], charger_id: str, since: datetime) -> bool:
    """Is there, within OPENING_WITHIN_S of `since`, a stretch of RESET_OPENING_S with no
    transaction on the charger? Read from its StartTransaction and StopTransaction (a
    message sent again after a lost answer counts once)."""
    until = since + timedelta(seconds=OPENING_WITHIN_S)
    changes = set()  # (when, +1 a session starts / -1 it ends, what tells it from a resend)
    for record in records:
        if record["charger_id"] != charger_id or record["message_type"] != "CALL":
            continue
        payload = record["payload"]
        if record["action"] == "StartTransaction":
            changes.add((payload["timestamp"], 1, payload["connectorId"]))
        elif record["action"] == "StopTransaction":
            changes.add((payload["timestamp"], -1, payload["transactionId"]))
    free: list[tuple[datetime, datetime]] = []  # stretches with no session
    running, free_from = 0, datetime.min.replace(tzinfo=since.tzinfo)
    for stamp, change, _ in sorted(changes):
        when = datetime.fromisoformat(stamp)
        if running == 0 and change > 0:
            free.append((free_from, when))
        running = max(0, running + change)
        if running == 0:
            free_from = when
    if running == 0:
        free.append((free_from, until))
    return any(
        (min(end, until) - max(start, since)).total_seconds() >= RESET_OPENING_S
        for start, end in free
    )


# --- A whole set -------------------------------------------------------------------------------


Job = tuple[int, int, str, dict[str, Any], str, str]
Check = Callable[[Path, AuthorizationList, Path], list[str]]


def _attempt(job: Job, check: Check = unfair) -> tuple[int, int, list[str]]:
    """One draw, checked. In a process of its own when several are checked at once (a run
    has its own event loop)."""
    index, attempt, name, scenario, work, id_tags = job
    folder = Path(work) / f"{name}-{attempt}"
    folder.mkdir(parents=True, exist_ok=True)
    scenario_file = folder / f"{name}.yaml"
    scenario_file.write_text(_yaml(scenario, ""), encoding="utf-8")
    reasons = check(scenario_file, load_authorization_list(Path(id_tags)), folder / "run")
    shutil.rmtree(folder, ignore_errors=True)
    return index, attempt, reasons


def build(
    set_seed: int,
    make_up: MakeUp,
    prefix: str,
    out: Path,
    fleet_file: Path,
    id_tags: Path,
    workers: int = 6,
    check: Check = unfair,
) -> dict[str, Any]:
    """Draw the set, check every scenario, draw again those that are not fair ones, and
    write the files and a manifest. Returns the manifest. `workers`: how many checks run
    at once, each in its own process; 1: one after the other, here (tests give their own
    `check`)."""
    out.mkdir(parents=True, exist_ok=True)
    work = out / ".work"
    fleet = load_fleet(fleet_file)
    tags = TagPool.from_authorization(load_authorization_list(id_tags)).accepted
    # The fleet's path as the checks see it (an absolute one), and as the kept file says it.
    kept_path = os.path.relpath(fleet_file, out)
    made = slots(set_seed, make_up)
    names = [f"{prefix}-{index + 1:03d}" for index in range(len(made))]
    attempts = [0] * len(made)
    rejected: list[list[str]] = [[] for _ in made]
    kept: dict[int, dict[str, Any]] = {}
    pending = list(range(len(made)))
    with ProcessPoolExecutor(max_workers=workers) if workers > 1 else _Here(check) as pool:
        while pending:
            jobs = []
            for index in pending:
                drawn = draw(set_seed, index, attempts[index], made[index], names[index],
                             fleet, str(fleet_file.resolve()), tags)  # fmt: skip
                jobs.append((index, attempts[index], names[index], drawn, str(work), str(id_tags)))
            still = []
            for (index, attempt, reasons), job in zip(pool.map(_attempt, jobs), jobs, strict=True):
                if not reasons:
                    kept[index] = {**job[3], "fleet": kept_path}
                    continue
                rejected[index].append(f"draw {attempt + 1}: " + "; ".join(reasons))
                attempts[index] += 1
                if attempts[index] >= ATTEMPTS:
                    raise RuntimeError(f"{names[index]}: no fair draw in {ATTEMPTS}: {reasons}")
                still.append(index)
            pending = still
    shutil.rmtree(work, ignore_errors=True)
    for index, scenario in kept.items():
        header = (
            f"# Generated: python -m ocpp_ops.eval.generator (set seed {set_seed}).\n"
            "# Ground truth: which problem is on which charger. Never shown to the agent.\n"
        )
        (out / f"{names[index]}.yaml").write_text(_yaml(scenario, header), encoding="utf-8")
    manifest = {
        "set_seed": set_seed,
        "make_up": {
            "single": make_up.single,
            "look-alike": make_up.look_alike,
            "pair": make_up.pair,
            "held-out": make_up.held_out,
        },
        "scenarios": [
            {
                "name": names[index],
                "kind": made[index].kind,
                "problems": list(made[index].faults),
                "placed": [entry["fault"] for entry in kept[index]["faults"]],
                "draws": attempts[index] + 1,
                "drawn_again_because": rejected[index],
            }
            for index in range(len(made))
        ],
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


class _Here:
    """As a process pool, for one check at a time in this process."""

    def __init__(self, check: Check) -> None:
        self._check = check

    def __enter__(self) -> "_Here":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def map(self, _: object, jobs: Sequence[Job]) -> list[tuple[int, int, list[str]]]:
        return [_attempt(job, self._check) for job in jobs]


def _yaml(scenario: dict[str, Any], header: str) -> str:
    return header + yaml.safe_dump(scenario, sort_keys=False, default_flow_style=None, width=100)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m ocpp_ops.eval.generator",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--set", choices=("dev", "test"), required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fleet", type=Path, default=Path("fleet.yaml"))
    parser.add_argument("--id-tags", type=Path, default=Path("id_tags.yaml"))
    parser.add_argument("--workers", type=int, default=6, help="checks run at the same time")
    parser.add_argument(
        "--seed-record", type=Path, help="test set: the record written by ocpp_ops.eval.drand"
    )
    args = parser.parse_args(argv)
    if args.set == "dev":
        seed, make_up, prefix = DEV_SEED, DEV, "dev"
    elif args.seed_record is None:
        sys.exit("--set test needs --seed-record: its seed comes from the beacon, never by hand")
    else:
        record = json.loads(args.seed_record.read_text(encoding="utf-8"))
        seed, make_up, prefix = int(record["test_seed"]), TEST, "test"
    manifest = build(seed, make_up, prefix, args.out, args.fleet, args.id_tags, args.workers)
    again = sum(scenario["draws"] - 1 for scenario in manifest["scenarios"])
    print(f"{len(manifest['scenarios'])} scenarios in {args.out}/ ({again} drawn again)")


if __name__ == "__main__":
    main()
