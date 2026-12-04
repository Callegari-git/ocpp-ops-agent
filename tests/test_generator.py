"""The scenario generator (eval/generator.py): a set's make-up, what is drawn for each
scenario, which problems may share a charger, and the check that a scenario is a fair one."""

import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from fakes import HEARTBEAT_INTERVAL, TEST_AUTHORIZATION
from ocpp_ops.csms.authorization import AuthorizationList, load_authorization_list
from ocpp_ops.eval import generator
from ocpp_ops.eval.generator import DEV, DEV_SEED, HELD_OUT, TEST, MakeUp, Slot
from ocpp_ops.faults.catalog import FAULTS
from ocpp_ops.faults.scenario import load_scenario
from ocpp_ops.fleet.config import load_fleet
from ocpp_ops.fleet.usage import TagPool

ROOT = Path(__file__).parent.parent
FLEET = load_fleet(ROOT / "fleet.yaml")
TAGS = ["TAG-A", "TAG-B"]

# --- The make-up of a set -----------------------------------------------------------------


def test_the_development_set_has_its_make_up_and_no_held_out_type() -> None:
    made = generator.slots(DEV_SEED, DEV)
    assert Counter(slot.kind for slot in made) == {"single": 20, "look-alike": 5, "pair": 5}
    singles = Counter(slot.faults[0] for slot in made if slot.kind == "single")
    assert set(singles) == set(generator.known()) and len(generator.known()) == 14
    assert all(count >= 1 for count in singles.values())
    named = {fault_id for slot in made for fault_id in slot.faults}
    assert not named & set(HELD_OUT)
    assert all(slot.faults[0][0] == "N" for slot in made if slot.kind == "look-alike")


def test_the_test_set_s_make_up_is_60_scenarios() -> None:
    assert (TEST.single, TEST.look_alike, TEST.pair, TEST.held_out, TEST.total) == (
        40,
        10,
        5,
        5,
        60,
    )
    if not set(HELD_OUT) <= set(FAULTS):
        # Until the held-out types exist, a test set cannot be drawn at all.
        with pytest.raises(ValueError, match="not in the catalog yet"):
            generator.slots(1, TEST)
        return
    made = generator.slots(1, TEST)
    singles = Counter(slot.faults[0] for slot in made if slot.kind == "single")
    assert all(singles[fault_id] >= 2 for fault_id in generator.known())
    assert Counter(slot.faults[0] for slot in made if slot.kind == "held-out") == {"A5": 3, "C6": 2}


def test_a_set_is_its_seed() -> None:
    assert generator.slots(DEV_SEED, DEV) == generator.slots(DEV_SEED, DEV)
    assert generator.slots(DEV_SEED, DEV) != generator.slots(DEV_SEED + 1, DEV)


# --- Which problems may share a charger ---------------------------------------------------


@pytest.mark.parametrize(
    ("one", "other", "why_not"),
    [
        ("B1", "B5", None),  # two connectors, two symptoms
        ("A1", "B1", None),  # the charger's own problem, and a connector's
        ("C2", "B4", None),
        ("B1", "B2", "the same symptom on one charger"),
        ("A1", "A2", "the same symptom on one charger"),
        ("C3", "C5", "the same symptom on one charger"),
        ("C3", "C2", "missing meter values would show on the other one's session"),
        ("C4", "B4", "missing meter values would show on the other one's session"),
        ("A4", "B1", "a silent charger hides everything else"),
        ("A1", "C3", "two problems of the charger as a whole"),
    ],
)
def test_two_problems_on_one_charger_must_stay_two_for_the_scoring(
    one: str, other: str, why_not: str | None
) -> None:
    allowed = why_not is None
    assert generator.can_share_a_charger(one, other) is allowed, why_not
    assert generator.can_share_a_charger(other, one) is allowed, why_not


def test_every_drawn_pair_may_share_a_charger() -> None:
    for seed in range(20):
        for slot in generator.slots(seed, MakeUp(single=0, look_alike=0, pair=10, held_out=0)):
            assert generator.can_share_a_charger(*slot.faults), slot.faults


# --- What is drawn for one scenario ---------------------------------------------------------


def _drawn(index: int, attempt: int = 0, slot: Slot | None = None) -> dict[str, Any]:
    slot = slot or generator.slots(DEV_SEED, DEV)[index]
    return generator.draw(DEV_SEED, index, attempt, slot, f"dev-{index + 1:03d}", FLEET, "f", TAGS)


def test_the_same_number_gives_the_same_scenario_and_another_draw_another_one() -> None:
    assert _drawn(4) == _drawn(4)
    assert _drawn(4) != _drawn(5)
    assert _drawn(4, attempt=1) != _drawn(4)
    assert _drawn(4, attempt=1)["faults"][0]["fault"] == _drawn(4)["faults"][0]["fault"]


def test_every_scenario_of_the_development_set_is_a_valid_scenario_file(tmp_path: Path) -> None:
    (tmp_path / "fleet.yaml").write_text((ROOT / "fleet.yaml").read_text())
    connectors = {spec.id: spec.connectors for spec in FLEET.chargers()}
    for index, slot in enumerate(generator.slots(DEV_SEED, DEV)):
        drawn = {**_drawn(index), "fleet": "fleet.yaml"}
        path = tmp_path / f"{drawn['name']}.yaml"
        path.write_text(generator._yaml(drawn, "# a header\n"))
        loaded = load_scenario(path).scenario  # the loader checks targets and parameters
        assert (loaded.name, loaded.kind, loaded.seed) == (drawn["name"], slot.kind, drawn["seed"])
        primary, mixed_in = loaded.faults[: len(slot.faults)], loaded.faults[len(slot.faults) :]
        assert tuple(entry.fault for entry in primary) == slot.faults
        # Up to two normal look-alikes, each on a charger of its own.
        assert len(mixed_in) <= 2 and all(entry.fault[0] == "N" for entry in mixed_in)
        chargers = [entry.charger for entry in loaded.faults]
        assert len(set(chargers)) == len(chargers) - (len(slot.faults) - 1)
        for entry in loaded.faults:
            assert 120 <= entry.at <= 1200
            assert entry.connector is None or 1 <= entry.connector <= connectors[entry.charger]
            assert entry.params.get("id_tag") in (None, *TAGS)


def test_two_problems_on_one_charger_are_drawn_apart() -> None:
    """On two connectors, and due at least 300 s apart: one's lost answer holds the
    charger's only CALL slot for minutes."""
    for index in range(40):
        first, second = _drawn(index, slot=Slot("pair", ("B4", "B1")))["faults"][:2]
        assert first["charger"] == second["charger"]
        assert first["connector"] != second["connector"]
        assert 300 <= second["at"] - first["at"] <= 600 and second["at"] <= 1200


# --- Is it a fair scenario? -----------------------------------------------------------------

SHOWN = "2026-11-24T12:10:00+00:00"


def _fault(**changes: Any) -> dict[str, Any]:
    """A problem of result.json that was injected, raised in time and left time to work."""
    fault: dict[str, Any] = {
        "fault": "B1",
        "charger": "CP_1",
        "cause": {},
        "injected_at": SHOWN,
        "symptom_at": SHOWN,
        "observe_s": 10,
        "outcome": {"detected_after_s": 3.0, "watched_s": 6000.0},
    }
    outcome = {**fault["outcome"], **changes.pop("outcome", {})}
    return {**fault, **changes, "outcome": outcome}


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        (_fault(), None),
        (_fault(injected_at=None), "not injected"),
        (_fault(symptom_at=None), "its symptom never showed"),
        (_fault(outcome={"detected_after_s": None}), "not raised within 10 s"),
        (_fault(outcome={"detected_after_s": 40.0}), "not raised within 10 s"),
        (_fault(outcome={"watched_s": 1509.0}), "1509 s left after its symptom, too few"),
        (_fault(observe_s=None, outcome={"detected_after_s": None}), None),
        (_fault(observe_s=None), "a normal situation for which monitoring opened an incident"),
    ],
)
def test_what_makes_a_scenario_unfair(fault: dict[str, Any], reason: str | None) -> None:
    reasons = generator._unfair_fault(fault, [])
    assert (reasons == []) if reason is None else (len(reasons) == 1 and reason in reasons[0])


def _session(connector: int, start_s: int, stop_s: int | None, number: int) -> list[dict[str, Any]]:
    """The log lines of one session on CP_1, counted in seconds from the symptom."""
    at = datetime.fromisoformat(SHOWN)

    def line(action: str, seconds: int, **payload: Any) -> dict[str, Any]:
        stamp = (at + timedelta(seconds=seconds)).isoformat()
        return {
            "charger_id": "CP_1",
            "message_type": "CALL",
            "action": action,
            "payload": {"timestamp": stamp, **payload},
        }

    lines = [line("StartTransaction", start_s, connectorId=connector)]
    if stop_s is not None:
        lines.append(line("StopTransaction", stop_s, transactionId=number))
    return lines


@pytest.mark.parametrize(
    ("sessions", "opening"),
    [
        ([], True),  # nobody else charges there
        ([(-600, 100)], True),  # the other session ends 100 s in: free from then on
        ([(-600, None)], False),  # it never ends
        ([(-600, 850)], False),  # free too late: 50 s left of the 15 minutes
        ([(60, 400), (500, 2000)], False),  # 60 s free, then 100 s: never 2 minutes
        ([(130, 2000)], True),  # 130 s free before the next driver
        ([(-600, 300), (310, 600)], True),  # busy, 10 s, busy, then free
    ],
)
def test_a_jammed_lock_needs_an_opening_for_its_reset(
    sessions: list[tuple[int, int | None]], opening: bool
) -> None:
    """2 minutes with no session on the charger, within 15 minutes of the symptom."""
    records = [
        line
        for number, (start, stop) in enumerate(sessions)
        for line in _session(2, start, stop, number)
    ]
    records += records[:1]  # a message sent again after a lost answer counts once
    shown = datetime.fromisoformat(SHOWN)
    assert generator._opening(records, "CP_1", shown) is opening
    jammed = _fault(fault="B4", cause={"unlock": "fails"}, observe_s=310)
    assert (generator._unfair_fault(jammed, records) == []) is opening
    stuck = _fault(fault="B4", cause={"unlock": "works"}, observe_s=310)
    assert generator._unfair_fault(stuck, records) == []  # an unlock needs no opening


SMALL_FLEET = f"""
seed: 1
heartbeat_interval: {HEARTBEAT_INTERVAL}
startup_jitter_seconds: 5
templates:
  - {{id_prefix: T-, vendor: V, model: M, connectors: 2, count: 3, current: AC}}
"""


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("{fault: A1, charger: T-001, at: 200, params: {value: 0}}", None),
        # Nobody ever charges on this fleet: missing meter values cannot be seen.
        ("{fault: C3, charger: T-001, at: 200}", "C3 on T-001: not raised within 600 s"),
    ],
    ids=["fair", "never raised"],
)
def test_the_check_runs_the_scenario_with_nobody_acting(
    tmp_path: Path, fault: str, reason: str | None
) -> None:
    (tmp_path / "fleet.yaml").write_text(SMALL_FLEET)
    scenario_file = tmp_path / "one.yaml"
    scenario_file.write_text(f"name: one\nseed: 3\nfleet: fleet.yaml\nfaults: [{fault}]\n")
    reasons = generator.unfair(scenario_file, TEST_AUTHORIZATION, tmp_path / "run")
    assert (reasons == []) if reason is None else (reason in " ".join(reasons))
    assert not (tmp_path / "run").exists()  # only the answer is kept


# --- A whole set -----------------------------------------------------------------------------


def test_a_set_is_written_with_its_manifest_and_unfair_draws_are_drawn_again(
    tmp_path: Path,
) -> None:
    checked: list[str] = []

    def first_draw_of_the_second_is_unfair(
        scenario_file: Path, authorization: AuthorizationList, folder: Path
    ) -> list[str]:
        checked.append(scenario_file.parent.name)
        assert load_scenario(scenario_file).scenario.name in scenario_file.name
        return ["B1 on X: not injected"] if scenario_file.parent.name == "mini-002-0" else []

    make_up = MakeUp(single=3, look_alike=1, pair=1, held_out=0)
    out = tmp_path / "sets" / "mini"
    manifest = generator.build(
        7,
        make_up,
        "mini",
        out,
        ROOT / "fleet.yaml",
        ROOT / "id_tags.yaml",
        workers=1,
        check=first_draw_of_the_second_is_unfair,
    )

    assert sorted(checked) == sorted([f"mini-00{n}-0" for n in range(1, 6)] + ["mini-002-1"])
    files = sorted(path.name for path in out.iterdir())
    assert files == ["manifest.json", *[f"mini-00{n}.yaml" for n in range(1, 6)]]
    assert manifest == json.loads((out / "manifest.json").read_text())
    assert manifest["set_seed"] == 7 and manifest["make_up"]["single"] == 3
    second = manifest["scenarios"][1]
    assert (second["name"], second["draws"]) == ("mini-002", 2)
    assert second["drawn_again_because"] == ["draw 1: B1 on X: not injected"]
    assert all(one["draws"] == 1 for one in manifest["scenarios"] if one["name"] != "mini-002")
    for one in manifest["scenarios"]:
        text = (out / f"{one['name']}.yaml").read_text()
        assert text.startswith("# Generated: python -m ocpp_ops.eval.generator (set seed 7).")
        loaded = load_scenario(out / f"{one['name']}.yaml")  # the fleet's path resolves
        assert loaded.scenario.kind == one["kind"] and len(loaded.chargers()) == 50
        assert [entry.fault for entry in loaded.scenario.faults] == one["placed"]


def test_a_test_set_needs_its_seed_from_the_beacon(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="never by hand"):
        generator.main(["--set", "test", "--out", str(tmp_path)])


# --- The development set in the repository --------------------------------------------------


def test_the_development_set_is_what_the_generator_draws_from_its_public_seed() -> None:
    """scenarios/dev/ holds 30 files and a manifest. Each file is, to the letter, the draw
    the manifest names (a later draw where the first ones were not fair): nothing was
    written by hand, and nothing of the two held-out types is in it."""
    dev = ROOT / "scenarios" / "dev"
    manifest = json.loads((dev / "manifest.json").read_text())
    assert manifest["set_seed"] == DEV_SEED
    assert manifest["make_up"] == {"single": 20, "look-alike": 5, "pair": 5, "held-out": 0}
    made = generator.slots(DEV_SEED, DEV)
    tags = TagPool.from_authorization(load_authorization_list(ROOT / "id_tags.yaml")).accepted
    assert len(manifest["scenarios"]) == len(made) == 30
    for index, (listed, slot) in enumerate(zip(manifest["scenarios"], made, strict=True)):
        name = f"dev-{index + 1:03d}"
        assert (listed["name"], listed["kind"], tuple(listed["problems"])) == (
            name,
            slot.kind,
            slot.faults,
        )
        drawn = generator.draw(
            DEV_SEED, index, listed["draws"] - 1, slot, name, FLEET, "../../fleet.yaml", tags
        )
        assert yaml.safe_load((dev / f"{name}.yaml").read_text()) == drawn, name
        assert len(listed["drawn_again_because"]) == listed["draws"] - 1
        assert not {entry["fault"] for entry in drawn["faults"]} & set(HELD_OUT)
        assert load_scenario(dev / f"{name}.yaml").scenario.kind == slot.kind
