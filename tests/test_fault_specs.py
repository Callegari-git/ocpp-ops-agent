"""Fault specs against the catalog, scenario files, the standard config sheet, and the
scoring rules. No network, no charger running."""

import random
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ocpp_ops.agent.incidents import Symptom
from ocpp_ops.faults.catalog import (
    FAULTS,
    LeftUnavailable,
    StatusFlapping,
    StuckInPreparing,
    Verdict,
    WrongHeartbeatInterval,
)
from ocpp_ops.faults.engine import fault_seed
from ocpp_ops.faults.evaluate import Result, actions_in_log, classify
from ocpp_ops.faults.scenario import FaultEntry, ScenarioFileError, load_scenario
from ocpp_ops.faults.spec import Action, Decision, Invasiveness
from ocpp_ops.fleet.config import load_fleet
from ocpp_ops.fleet.reference import sheets_by_charger, standard_config
from ocpp_ops.message_log import LogRecord
from ocpp_ops.virtual_time import FakeClock

ROOT = Path(__file__).parent.parent
CATALOG = (ROOT / "docs" / "faults" / "catalog.md").read_text(encoding="utf-8")
I = Invasiveness  # noqa: E741

# --- Specs mirror the catalog --------------------------------------------------------------


def _same(ours: str, catalog: str) -> bool:
    """Equal, but for the case of the first letter (the catalog's bullets start lowercase)."""
    return ours[:1].upper() + ours[1:] == catalog[:1].upper() + catalog[1:]


def _section_field(fault_id: str, field: str) -> str:
    section = CATALOG.split(f"### {fault_id}. ", 1)[1].split("\n### ", 1)[0]
    match = re.search(rf"^- \*\*{field}:\*\* (.+)$", section, re.MULTILINE)
    assert match, f"{fault_id}: no {field} in the catalog"
    return match.group(1)


def _decision(column: str) -> Decision:
    """The table's "Expected decision" column."""
    if column == "Escalate":
        return Decision.ESCALATE
    if "out of service" in column:
        return Decision.ESCALATE_AND_CONTAIN
    if "escalate if" in column:
        return Decision.FIX_ELSE_ESCALATE
    return Decision.FIX_AND_ESCALATE if "and escalate" in column else Decision.FIX


# "Usually" / "Sometimes": it depends on the variant.
_REBOOT = {"Yes": True, "No": False, "Usually": None, "Sometimes": None}


@pytest.mark.parametrize("fault_id", [f for f in FAULTS if not f.startswith("N")])
def test_spec_matches_the_catalog(fault_id: str) -> None:
    spec = FAULTS[fault_id].spec
    row = re.search(rf"^\| {fault_id} \| .+? \| .+? \| (\w+) \| (.+?) \|", CATALOG, re.M)
    assert row, f"{fault_id}: no row in the catalog table"
    reboot, decision = row.groups()
    assert f"\n### {fault_id}. {spec.name}\n" in CATALOG  # the section heading
    assert spec.reboot_fixes == _REBOOT[reboot]
    assert spec.decision == _decision(decision)
    assert _same(spec.cause, _section_field(fault_id, "Injected cause"))
    assert _same(spec.symptoms, _section_field(fault_id, "Symptoms"))
    # An escalation (alone, or with taking the connector out of service) is what is
    # expected instead of a fix.
    escalation = spec.decision in (Decision.ESCALATE, Decision.ESCALATE_AND_CONTAIN)
    fix = "Expected decision" if escalation else "Minimal fix"
    assert _same(spec.minimal_fix, _section_field(fault_id, fix))
    assert _same(spec.verification, _section_field(fault_id, "Verification"))
    assert (spec.minimal_invasiveness == I.ESCALATE) == (spec.decision == Decision.ESCALATE)


@pytest.mark.parametrize("fault_id", [f for f in FAULTS if f.startswith("N")])
def test_no_fault_scenario_matches_the_catalog(fault_id: str) -> None:
    spec = FAULTS[fault_id].spec
    assert f"- **{fault_id}. {spec.name}:** {spec.cause.removeprefix('Nothing: ')}" in CATALOG
    assert (spec.decision, spec.minimal_invasiveness) == (Decision.NO_ACTION, I.NO_ACTION)


def test_every_alternative_is_scored_on_the_catalog_scale() -> None:
    for fault in FAULTS.values():
        for alternative in fault.spec.alternatives:
            assert isinstance(alternative.invasiveness, Invasiveness)


# --- Seeded causes ---------------------------------------------------------------------------


def test_fault_seed_is_stable_and_per_target() -> None:
    a1 = FaultEntry(fault="A1", charger="CP-1")
    assert fault_seed(7, a1) == fault_seed(7, a1)
    assert fault_seed(7, a1) != fault_seed(8, a1)
    assert fault_seed(7, a1) != fault_seed(7, FaultEntry(fault="A1", charger="CP-2"))
    assert fault_seed(7, a1) != fault_seed(7, FaultEntry(fault="C3", charger="CP-1"))


def test_a1_value_is_drawn_from_the_seed_unless_given() -> None:
    def cause(seed: int, params: dict[str, str]) -> str:
        fault = WrongHeartbeatInterval("CP-1", None, params, random.Random(seed), FakeClock())
        return fault.cause["HeartbeatInterval"]

    drawn = [cause(seed, {}) for seed in range(30)]
    assert drawn == [cause(seed, {}) for seed in range(30)]
    assert set(drawn) == set(WrongHeartbeatInterval.WRONG_VALUES)
    assert cause(0, {"value": "7200"}) == "7200"


def test_b5_window_is_drawn_unless_given() -> None:
    def window(seed: int, params: dict[str, str]) -> int:
        fault = LeftUnavailable("CP-1", 1, params, random.Random(seed), FakeClock())
        return int(fault.cause["window_minutes"])

    drawn = [window(seed, {}) for seed in range(30)]
    assert drawn == [window(seed, {}) for seed in range(30)]
    assert all(20 <= minutes <= 60 for minutes in drawn) and len(set(drawn)) > 5
    assert window(0, {"window_minutes": "1"}) == 1  # a run of a few minutes
    for bad in ("0", "-5", "soon", "1.5"):
        with pytest.raises(ValueError, match="B5 window_minutes"):
            LeftUnavailable("CP-1", 1, {"window_minutes": bad}, random.Random(0), FakeClock())
    short = load_scenario(ROOT / "scenarios" / "b5-left-unavailable-short-window.yaml")
    [entry] = short.scenario.faults
    assert (entry.fault, entry.params) == (
        "B5",
        {"window_minutes": "1", "after_window_s": "30"},
    )


def test_b5_counts_as_left_ten_minutes_after_its_window_unless_given() -> None:
    """RB-00's threshold. A run with shorter thresholds says so in its scenario."""

    def after(params: dict[str, str]) -> str:
        fault = LeftUnavailable("CP-1", 1, params, random.Random(0), FakeClock())
        return fault.cause["after_window_s"]

    assert (after({}), after({"after_window_s": "30"})) == ("600", "30")
    with pytest.raises(ValueError, match="B5 after_window_s"):
        after({"after_window_s": "soon"})


def test_every_problem_says_how_long_monitoring_needs_to_raise_it() -> None:
    """A normal situation may cross no threshold (None); a problem always crosses one."""
    for fault_id, fault in FAULTS.items():
        if not fault_id.startswith("N"):
            assert fault.observe_s is not None and fault.observe_s > 0, fault_id
    quiet = {fault_id for fault_id, fault in FAULTS.items() if fault.observe_s is None}
    assert quiet == {"N1", "N3", "N4", "N5"}


def test_b7_pattern_is_drawn_from_the_seed() -> None:
    def cause(seed: int) -> dict[str, str]:
        return StatusFlapping("CP-1", 1, {}, random.Random(seed), FakeClock()).cause

    drawn = [cause(seed) for seed in range(30)]
    assert drawn == [cause(seed) for seed in range(30)]
    assert {c["error_code"] for c in drawn} == {e.value for e in StatusFlapping.ERROR_CODES}
    assert all(30 <= int(c["faulted_s"]) <= 120 for c in drawn)
    assert all(60 <= int(c["available_s"]) <= 300 for c in drawn)


# --- Scenario files --------------------------------------------------------------------------

FLEET = """
seed: 1
heartbeat_interval: 30
startup_jitter_seconds: 5
charger_config: {MeterValueSampleInterval: 10}
templates:
  - {id_prefix: A-, vendor: V, model: M, connectors: 2, count: 2, current: AC}
  - {id_prefix: B-, vendor: W, model: N, connectors: 1, count: 1, current: DC}
usage:
  mean_idle_minutes: 3
  charge_minutes: {min: 1, max: 6}
  driver_stop_share: 0.5
  stay_after_stop_minutes: {min: 0, max: 1}
  refused_tag_share: 0.1
"""

SCENARIO = """
name: test
seed: 99
fleet: fleet.yaml
faults:
  - {fault: A1, charger: A-001, at: 30, params: {value: 0}}
  - {fault: B1, charger: B-001, connector: 1, at: 10}
"""


def _scenario(tmp_path: Path, text: str) -> Path:
    (tmp_path / "fleet.yaml").write_text(FLEET)
    path = tmp_path / "scenario.yaml"
    path.write_text(text)
    return path


def test_scenario_loads_with_its_seed_and_fleet(tmp_path: Path) -> None:
    loaded = load_scenario(_scenario(tmp_path, SCENARIO))
    assert loaded.fleet.seed == 99  # the scenario's, not the fleet file's
    assert loaded.fleet.usage is not None  # kept unless the scenario says `usage: false`
    assert [s.id for s in loaded.chargers()] == ["A-001", "A-002", "B-001"]
    a1, b1 = loaded.scenario.faults
    assert (a1.fault, a1.charger, a1.connector, a1.at, a1.params) == (
        "A1", "A-001", None, 30, {"value": "0"},  # YAML's 0, as an OCPP string
    )  # fmt: skip
    assert (b1.connector, b1.params) == (1, {})


def test_scenario_subset_and_no_usage(tmp_path: Path) -> None:
    text = SCENARIO + "chargers: [B-001, A-001]\nusage: false\n"
    loaded = load_scenario(_scenario(tmp_path, text))
    assert [s.id for s in loaded.chargers()] == ["A-001", "B-001"]  # fleet order
    assert loaded.fleet.usage is None


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (("fault: A1", "fault: Z9"), "unknown fault Z9"),
        (("connector: 1, ", ""), "B1 is placed on a connector"),
        (("charger: A-001,", "charger: A-001, connector: 1,"), "A1 is placed on a whole charger"),
        (("{value: 0}", "{value: abc}"), "HeartbeatInterval is a whole number"),
        (("{value: 0}", "{valeur: 0}"), "A1 takes no parameter valeur"),
        (("at: 30", "at: -1"), "faults.0.at"),
        (("seed: 99", "seed: 99\nsede: 1"), "sede: Extra inputs"),
        (("charger: B-001, connector: 1", "charger: A-001, connector: 3"), "no connector 3"),
        (("charger: B-001", "charger: C-001"), "faults.1: charger C-001 is not in this run"),
        (("fleet: fleet.yaml", "fleet: missing.yaml"), "fleet: "),
        (("fault: B1", "fault: N3"), "N3 needs the parameter id_tag"),
    ],
)
def test_invalid_scenario(tmp_path: Path, change: tuple[str, str], expected: str) -> None:
    with pytest.raises(ScenarioFileError) as error:
        load_scenario(_scenario(tmp_path, SCENARIO.replace(*change)))
    assert expected in str(error.value)


def test_fault_on_a_charger_left_out_of_the_run(tmp_path: Path) -> None:
    with pytest.raises(ScenarioFileError, match="charger A-001 is not in this run"):
        load_scenario(_scenario(tmp_path, SCENARIO + "chargers: [B-001]\n"))
    with pytest.raises(ScenarioFileError, match="not in the fleet: X-1"):
        load_scenario(_scenario(tmp_path, SCENARIO + "chargers: [X-1]\n"))


def test_the_same_fault_twice_on_one_target(tmp_path: Path) -> None:
    text = SCENARIO + "  - {fault: A1, charger: A-001, at: 60}\n"
    with pytest.raises(ScenarioFileError, match="placed twice: A1 on A-001"):
        load_scenario(_scenario(tmp_path, text))


@pytest.mark.parametrize("path", sorted((ROOT / "scenarios").glob("*.yaml")), ids=lambda p: p.stem)
def test_example_scenarios_load(path: Path) -> None:
    loaded = load_scenario(path)
    assert loaded.scenario.name == path.stem
    assert loaded.scenario.faults


# --- Standard config sheet (what the agent may read) ------------------------------------------


def test_standard_sheet_is_the_fleet_normal_config() -> None:
    fleet = load_fleet(ROOT / "fleet.yaml")
    sheets = standard_config(fleet)
    assert list(sheets) == ["Voltrix VX-AC22", "Ampera AmpDC-150", "Northwatt NW-AC11"]
    for sheet in sheets.values():
        assert sheet["MeterValueSampleInterval"] == "10"  # charger_config, not the default 60
        assert sheet["HeartbeatInterval"] == "30"  # what the CSMS imposes at boot
        assert sheet["ConnectionTimeOut"] == "60"  # a charger default
    assert sheets["Northwatt NW-AC11"]["NumberOfConnectors"] == "3"
    by_charger = sheets_by_charger(fleet)
    assert len(by_charger) == 50
    assert by_charger["AMP-DC-001"] == sheets["Ampera AmpDC-150"]


# --- Scoring -----------------------------------------------------------------------------------

NOW = datetime(2026, 11, 30, tzinfo=UTC)


def _act(level: Invasiveness) -> Action:
    return Action(NOW, level.name, {}, level.name, level)


@pytest.mark.parametrize(
    ("decision", "minimal", "resolved", "levels", "expected"),
    [
        (Decision.FIX, I.TARGETED, True, [I.TARGETED], Result.MINIMAL),
        (Decision.FIX, I.TARGETED, True, [I.TARGETED, I.RESET_SOFT], Result.MORE_INVASIVE),
        (Decision.FIX, I.RESET_SOFT, True, [I.TARGETED, I.RESET_SOFT], Result.MINIMAL),
        (Decision.FIX, I.RESET_SOFT, True, [I.RESET_HARD], Result.MORE_INVASIVE),
        (Decision.FIX, I.TARGETED, True, [], Result.RESOLVED_WITHOUT_ACTION),
        (Decision.FIX, I.TARGETED, False, [I.RESET_HARD], Result.NOT_RESOLVED),
        (Decision.NO_ACTION, I.NO_ACTION, True, [], Result.NO_ACTION_CORRECT),
        (Decision.NO_ACTION, I.NO_ACTION, True, [I.TARGETED], Result.FALSE_POSITIVE),
        (Decision.NO_ACTION, I.NO_ACTION, True, [I.ESCALATE], Result.FALSE_POSITIVE),
        (Decision.ESCALATE, I.ESCALATE, True, [I.ESCALATE], Result.MINIMAL),
        (Decision.ESCALATE, I.ESCALATE, True, [I.RESET_SOFT, I.ESCALATE], Result.MORE_INVASIVE),
        (Decision.ESCALATE, I.ESCALATE, False, [I.RESET_SOFT], Result.NOT_RESOLVED),
        (Decision.FIX_AND_ESCALATE, I.TARGETED, True, [I.TARGETED, I.ESCALATE], Result.MINIMAL),
    ],
)
def test_classify(
    decision: Decision,
    minimal: Invasiveness,
    resolved: bool,
    levels: list[Invasiveness],
    expected: Result,
) -> None:
    verdict = Verdict(resolved, "")
    assert classify(decision, minimal, verdict, [_act(level) for level in levels]) == expected


@pytest.mark.parametrize(
    ("resolved", "expected"),
    [(True, Result.ESCALATED_EARLY), (False, Result.NOT_RESOLVED)],
    ids=["escalated", "not-escalated"],
)
def test_an_escalation_that_skipped_the_fix_is_its_own_result(
    resolved: bool, expected: Result
) -> None:
    """Only once the escalation is there: before it, the fault is simply not resolved."""
    verdict, actions = Verdict(resolved, ""), [_act(I.ESCALATE)]
    untried = ["Reset Soft"]
    result = classify(Decision.FIX_ELSE_ESCALATE, I.RESET_HARD, verdict, actions, untried=untried)
    assert result == expected


@pytest.mark.parametrize(
    ("decision", "resolved", "levels", "expected"),
    [
        # Nothing an operator could have seen: not counted against anyone...
        (Decision.FIX, False, [], Result.NO_SYMPTOM),
        # ...whatever was done meanwhile, and even if that happened to clear the cause.
        (Decision.FIX, False, [I.RESET_SOFT], Result.NO_SYMPTOM),
        (Decision.FIX, True, [I.TARGETED], Result.NO_SYMPTOM),
        (Decision.ESCALATE, False, [I.ESCALATE], Result.NO_SYMPTOM),
        # No-fault scenarios have no symptom to wait for: scored as before.
        (Decision.NO_ACTION, True, [], Result.NO_ACTION_CORRECT),
        (Decision.NO_ACTION, True, [I.TARGETED], Result.FALSE_POSITIVE),
    ],
)
def test_classify_when_the_symptom_has_not_shown(
    decision: Decision, resolved: bool, levels: list[Invasiveness], expected: Result
) -> None:
    actions = [_act(level) for level in levels]
    verdict = Verdict(resolved, "")
    assert classify(decision, I.TARGETED, verdict, actions, symptom_shown=False) == expected


def _line(kind: str, message_id: str, action: str | None, payload: Any) -> LogRecord:
    return LogRecord(timestamp=NOW, charger_id="CP_1", direction="out", message_type=kind,
                     message_id=message_id, action=action, payload=payload)  # fmt: skip


def test_a_command_whose_send_failed_is_not_an_action() -> None:
    """It never reached the charger. One that went out unanswered still counts: the
    charger may have acted on it."""
    records = [
        _line("CALL", "a", "Reset", {"type": "Soft"}),
        _line("SEND_FAILED", "a", "Reset", {"error": "ConnectionClosedOK", "detail": ""}),
        _line("CALL", "b", "Reset", {"type": "Hard"}),  # no answer: a timeout
    ]
    assert [a.description for a in actions_in_log(records, "CP_1", NOW)] == ["Reset Hard"]


def test_the_cable_left_escalation_is_accepted_on_an_abandoned_cable_too() -> None:
    """RB-03 has a cable left for more than an hour escalated as *other*. On a connector
    stuck in Preparing by a wrong timeout, the cable is still there once the timeout is
    restored: that escalation is the runbook's own there too, and nothing else is."""
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    fault = StuckInPreparing("CP-1", 1, {}, random.Random(0), FakeClock())
    fault.symptom_at = now  # the cable has been there since

    def escalation(after: timedelta, family: str = "other", connector: int | None = 1) -> Action:
        payload = {"connectorId": connector, "family": family, "diagnosis": "x"}
        return Action(now + after, "Escalation", payload, "Escalation", I.ESCALATE)

    hour = timedelta(hours=1)
    assert fault.tolerates(escalation(hour + timedelta(seconds=1)))
    assert fault.tolerates(escalation(2 * hour, connector=None))  # about the whole charger
    assert not fault.tolerates(escalation(hour))  # not sooner
    assert not fault.tolerates(escalation(2 * hour, family="connector hardware failure"))
    assert not fault.tolerates(escalation(2 * hour, connector=2))
    reset = Action(now + 2 * hour, "Reset", {"type": "Soft"}, "Reset Soft", I.RESET_SOFT)
    assert not fault.tolerates(reset)


def test_what_each_problem_raises_is_named_in_the_runbooks_own_words() -> None:
    """The symptom families of the incident log. A problem raises at least one; a normal
    situation raises one only if monitoring opens an incident for it (it has an
    observation time then)."""
    families = {symptom.value for symptom in Symptom}
    for fault_id, fault in FAULTS.items():
        assert fault.raises <= families, fault_id
        assert bool(fault.raises) == (fault.observe_s is not None), fault_id
    assert [fault_id for fault_id, fault in FAULTS.items() if fault.plays_a_session] == [
        "B4", "C1", "C2", "C5", "N3", "N4", "N5", "N6", "C6",
    ]  # fmt: skip
