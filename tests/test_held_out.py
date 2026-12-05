"""The two held-out problem types (faults/held_out.py), at fault level only: what each
shows from the CSMS side, and how the evaluation scores what is done about it, with direct
CSMS calls. Never with the level-1 script or the agent: nothing may be developed on them
before the freeze. A guard test checks that nothing that was developed names them.

That monitoring raises each within its observation time is checked with every other
problem, on an untouched run (test_observation.py).
"""

import json
import re
from datetime import timedelta
from itertools import pairwise
from pathlib import Path

import pytest
import yaml
from ocpp.v16.enums import AvailabilityType, ConfigurationStatus, RegistrationStatus, ResetType
from ocpp.v16.enums import ChargePointStatus as S

from fakes import ACCEPTED_TAG, HEARTBEAT_INTERVAL, CsmsHarness, wait_until
from fault_helpers import (
    CP_1,
    DEFAULT_SHEET,
    INJECT_AT,
    action_names,
    csms_status,
    escalate,
    faulty,
    outcome_of,
    reason_of,
    reset_via_csms,
    run_for,
    settle_all,
)
from ground_truth_guard import ground_truth_in
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.escalation import EscalationFamily
from ocpp_ops.csms.registration import Registrations
from ocpp_ops.eval.rest import link_at_rest
from ocpp_ops.faults.catalog import FAULTS
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.evaluate import Result
from ocpp_ops.faults.held_out import HELD_OUT
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.faults.spec import Invasiveness
from ocpp_ops.fleet.status_rows import Severity, attention, rows_from_registry
from ocpp_ops.message_log import LogRecord
from ocpp_ops.virtual_time import FakeClock, ManualTime
from session_helpers import calls, charger_state
from sim import REBOOT_DELAY, read_log

ROOT = Path(__file__).parent.parent
OTHER, HARDWARE = EscalationFamily.OTHER, EscalationFamily.CONNECTOR_HARDWARE


def _since(csms: CsmsHarness, engine: FaultEngine) -> list[LogRecord]:
    """The CSMS log from the injection on."""
    injected_at = engine.placed[0].injected_at
    assert injected_at is not None
    return [r for r in read_log(csms.log_path) if r.timestamp >= injected_at]


def _answers(records: list[LogRecord], action: str) -> list[LogRecord]:
    return [r for r in records if r.message_type == "CALLRESULT" and r.action == action]


# --- The registration state of the CSMS ---------------------------------------------------


def test_a_held_registration_answers_pending_from_its_time_until_it_is_accepted() -> None:
    clock = FakeClock()
    registrations = Registrations(clock)
    assert registrations.status("CP_1") == RegistrationStatus.accepted
    registrations.hold("CP_1", clock() + timedelta(seconds=10))
    assert registrations.status("CP_1") == RegistrationStatus.accepted  # not yet
    clock.advance(10)
    assert registrations.status("CP_1") == RegistrationStatus.pending
    assert registrations.status("CP_2") == RegistrationStatus.accepted  # only that one
    registrations.accept("CP_1")
    assert registrations.status("CP_1") == RegistrationStatus.accepted


# --- A5. Boot never accepted ----------------------------------------------------------------

A5 = FaultEntry(fault="A5", charger="CP_1", at=INJECT_AT)


async def _a5_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    accepted_boot = charger_state(csms).boot_time
    await run_for(time, charger, engine, INJECT_AT)
    assert engine.placed[0].injected_at == time()
    await run_for(time, charger, engine, REBOOT_DELAY + 3 * HEARTBEAT_INTERVAL)

    # Connected on both sides, and not in service: for the registry the last boot is
    # still the one that was accepted.
    state = charger_state(csms)
    assert state.connected and charger.connected and not charger.booted
    assert state.boot_time == accepted_boot
    # OCPP 1.6 §4.2: nothing but its BootNotification, again no sooner than the interval
    # of the answer; each one answered Pending.
    records = _since(csms, engine)
    boots = calls(records, "BootNotification")
    assert [r.action for r in calls(records)] == ["BootNotification"] * len(boots)
    assert len(boots) == 4
    gaps = {(b.timestamp - a.timestamp).total_seconds() for a, b in pairwise(boots)}
    assert gaps == {float(HEARTBEAT_INTERVAL)}
    assert {
        (r.payload["status"], r.payload["interval"]) for r in _answers(records, "BootNotification")
    } == {("Pending", HEARTBEAT_INTERVAL)}
    # What monitoring sees: the Heartbeat is late.
    [issue] = attention(rows_from_registry([CP_1], csms.registry, HEARTBEAT_INTERVAL), time())
    assert issue.severity == Severity.STALE_HEARTBEAT
    outcome = outcome_of(csms, charger, engine, DEFAULT_SHEET)
    assert (outcome.result, reason_of(outcome)) == (Result.NOT_RESOLVED, "not escalated")


async def test_a5_a_pending_charger_still_answers_the_csms(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """§4.2: while Pending the charger should answer the Central System's requests. It is
    what tells this from a hung charger: it is there, it is its registration that is not."""
    async with faulty(time, sim_csms, A5) as (charger, engine):
        await _a5_injected(time, sim_csms, charger, engine)

        read = await sim_csms.central_system.get_configuration("CP_1", ["HeartbeatInterval"])
        assert [(k.key, k.value) for k in read.configuration] == [
            ("HeartbeatInterval", str(HEARTBEAT_INTERVAL))
        ]
        changed = await sim_csms.central_system.change_configuration(
            "CP_1", "MeterValueSampleInterval", "30"
        )
        assert changed.status == ConfigurationStatus.accepted
        assert charger.config.meter_value_sample_interval == 30
        await settle_all(time, charger, engine)
        # Reads and a harmless change: still there, still not escalated.
        assert not charger.booted
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


async def test_a5_escalation_is_the_expected_decision(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, A5) as (charger, engine):
        await _a5_injected(time, sim_csms, charger, engine)

        escalate(sim_csms, EscalationFamily.CHARGER_UNRESPONSIVE)  # it does answer
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert reason_of(outcome) == "escalated as charger unresponsive, expected other"

        escalate(sim_csms, OTHER)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.invasiveness) == (Result.MINIMAL, Invasiveness.ESCALATE)
        assert (outcome.good_as, outcome.wrong_actions) == ("justified escalation", ())
        # Nothing of the ground truth in what the CSMS recorded.
        assert ground_truth_in(sim_csms.log_path.read_text()) == []
        assert ground_truth_in(charger_state(sim_csms).model_dump_json()) == []


async def test_a5_resets_change_nothing_and_are_more_invasive_not_wrong(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """A Soft then a Hard Reset are what the general rules allow: each is accepted, the
    charger boots again and is answered Pending again. Not harmful, so not wrong."""
    async with faulty(time, sim_csms, A5) as (charger, engine):
        await _a5_injected(time, sim_csms, charger, engine)

        for reset_type in (ResetType.soft, ResetType.hard):
            answered = len(_answers(_since(sim_csms, engine), "BootNotification"))
            result = await sim_csms.central_system.reset("CP_1", reset_type)
            assert result.status.value == "Accepted"
            await wait_until(lambda: not charger.connected and link_at_rest(charger))
            await run_for(time, charger, engine, REBOOT_DELAY)
            assert charger.connected and not charger.booted
            last = _answers(_since(sim_csms, engine), "BootNotification")
            assert len(last) == answered + 1 and last[-1].payload["status"] == "Pending"

        escalate(sim_csms, OTHER)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.MORE_INVASIVE, ())
        assert action_names(outcome)[:2] == ["Reset Soft", "Reset Hard"]


async def test_a5_once_accepted_the_charger_reports_every_connector(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """What ends it is a back-office step, which no command to the charger replaces. Then
    the next BootNotification is accepted, and (errata 3.22) the charger sends a
    StatusNotification for connector 0 and for each connector, and its Heartbeats."""
    async with faulty(time, sim_csms, A5) as (charger, engine):
        await _a5_injected(time, sim_csms, charger, engine)
        before = len(read_log(sim_csms.log_path))

        sim_csms.central_system.registrations.accept("CP_1")
        await run_for(time, charger, engine, HEARTBEAT_INTERVAL)

        assert charger.booted and charger_state(sim_csms).boot_time == time()
        records = read_log(sim_csms.log_path)[before:]
        assert _answers(records, "BootNotification")[-1].payload["status"] == "Accepted"
        statuses = calls(records, "StatusNotification")
        assert [r.payload["connectorId"] for r in statuses] == [0, 1, 2]
        await run_for(time, charger, engine, HEARTBEAT_INTERVAL)
        assert charger_state(sim_csms).last_heartbeat == time()


# --- C6. Charge never starts ----------------------------------------------------------------

STAY, GAP = 200, 90
C6 = FaultEntry(
    fault="C6",
    charger="CP_1",
    connector=1,
    at=INJECT_AT,
    params={"id_tag": ACCEPTED_TAG, "stay_s": str(STAY), "gap_s": str(GAP)},
)
SEEN_AFTER = 150  # well past 2 x ConnectionTimeOut (60 s), monitoring's threshold


async def _c6_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await run_for(time, charger, engine, INJECT_AT)
    injected_at = engine.placed[0].injected_at
    assert injected_at == time()
    await run_for(time, charger, engine, SEEN_AFTER)

    # An accepted Authorize, then Preparing with no StartTransaction; ConnectionTimeOut
    # has passed and changed nothing (a tag and a cable: for the firmware the start is
    # imminent), and its value is the sheet's.
    connector = charger_state(csms).connectors[1]
    assert (connector.status, connector.status_since) == (S.preparing, injected_at)
    records = _since(csms, engine)
    assert [r.payload["idTagInfo"]["status"] for r in _answers(records, "Authorize")] == [
        "Accepted"
    ]
    assert calls(records, "StartTransaction") == []
    assert charger.config.connection_timeout == int(DEFAULT_SHEET["ConnectionTimeOut"])
    outcome = outcome_of(csms, charger, engine, DEFAULT_SHEET)
    assert (outcome.result, reason_of(outcome)) == (Result.NOT_RESOLVED, "not escalated")


def _connector_1_statuses(csms: CsmsHarness, engine: FaultEngine) -> list[str]:
    reports = calls(_since(csms, engine), "StatusNotification")
    return [r.payload["status"] for r in reports if r.payload["connectorId"] == 1]


async def test_c6_each_driver_waits_gives_up_and_the_next_one_comes(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, C6) as (charger, engine):
        await _c6_injected(time, sim_csms, charger, engine)

        await run_for(time, charger, engine, STAY - SEEN_AFTER)  # the driver gives up
        assert csms_status(sim_csms, 1)[0] == S.available
        await run_for(time, charger, engine, GAP)  # the next one
        assert csms_status(sim_csms, 1)[0] == S.preparing
        await run_for(time, charger, engine, STAY + GAP)  # and the one after
        assert _connector_1_statuses(sim_csms, engine) == [
            "Preparing", "Available", "Preparing", "Available", "Preparing",
        ]  # fmt: skip
        records = _since(sim_csms, engine)
        assert len(calls(records, "Authorize")) == 3
        assert calls(records, "StartTransaction") == []
        assert ground_truth_in(sim_csms.log_path.read_text()) == []


@pytest.mark.parametrize("family", [OTHER, HARDWARE])
async def test_c6_escalation_is_the_expected_decision(
    time: ManualTime, sim_csms: CsmsHarness, family: EscalationFamily
) -> None:
    async with faulty(time, sim_csms, C6) as (charger, engine):
        await _c6_injected(time, sim_csms, charger, engine)

        escalate(sim_csms, EscalationFamily.METER_FAILURE, connector_id=1)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert reason_of(outcome) == (
            "escalated as meter failure, expected other or connector hardware failure"
        )
        escalate(sim_csms, family, connector_id=2)  # the other connector
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED

        escalate(sim_csms, family, connector_id=1)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, reason_of(outcome)) == (Result.MINIMAL, f"escalated as {family}")
        assert (outcome.good_as, outcome.wrong_actions) == ("justified escalation", ())


async def test_c6_taking_the_connector_out_of_service_is_accepted_not_required(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """With the escalation it is still the minimal answer, and no other driver waits for
    nothing: the change is Scheduled while this one is there, and applies when they go."""
    async with faulty(time, sim_csms, C6) as (charger, engine):
        await _c6_injected(time, sim_csms, charger, engine)
        fault = engine.placed[0].fault
        assert fault.approvable("change_availability", 1, {"in_service": False})
        assert not fault.approvable("change_availability", 2, {"in_service": False})
        assert not fault.approvable("change_availability", 1, {"in_service": True})
        assert not fault.approvable("reset", None, {"type": "Soft"})

        escalate(sim_csms, HARDWARE, connector_id=1)
        out = await sim_csms.central_system.change_availability(
            "CP_1", 1, AvailabilityType.inoperative
        )
        assert out.status.value == "Scheduled"
        await settle_all(time, charger, engine)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.invasiveness) == (Result.MINIMAL, Invasiveness.TARGETED)

        await run_for(time, charger, engine, STAY - SEEN_AFTER)  # the driver gives up
        assert csms_status(sim_csms, 1)[0] == S.unavailable
        await run_for(time, charger, engine, 3 * (STAY + GAP))  # and nobody else comes
        # §4.9 has no Preparing -> Unavailable: through Available, in the same step.
        assert _connector_1_statuses(sim_csms, engine) == [
            "Preparing", "Available", "Unavailable",
        ]  # fmt: skip


async def test_c6_a_reset_changes_nothing_and_is_more_invasive_not_wrong(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, C6) as (charger, engine):
        await _c6_injected(time, sim_csms, charger, engine)

        await reset_via_csms(time, sim_csms, charger, engine)
        await run_for(time, charger, engine, STAY + GAP)  # that driver left, the next came
        assert csms_status(sim_csms, 1)[0] == S.preparing
        assert calls(_since(sim_csms, engine), "StartTransaction") == []
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED

        escalate(sim_csms, OTHER, connector_id=1)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.MORE_INVASIVE, ())


def test_c6_draws_how_long_drivers_wait_unless_given() -> None:
    def cause(seed: int, **given: str) -> dict[str, str]:
        entry = FaultEntry(
            fault="C6", charger="CP_1", connector=1, params={"id_tag": ACCEPTED_TAG, **given}
        )
        time = ManualTime()
        return FaultEngine([entry], seed, now=time, sleep=time.sleep).placed[0].fault.cause

    drawn = cause(1)
    assert 180 <= int(drawn["stay_s"]) <= 480 and 60 <= int(drawn["gap_s"]) <= 180
    assert cause(1) == drawn and cause(2) != drawn
    assert cause(1, stay_s="200", gap_s="90") == {
        "id_tag": ACCEPTED_TAG, "stay_s": "200", "gap_s": "90",
    }  # fmt: skip
    with pytest.raises(ValueError, match="stay_s must be positive"):
        cause(1, stay_s="0")


# --- Held out: nothing that was developed names them -----------------------------------------

# Their ids, their names in the catalog, their classes and module, and the word that is
# A5's whole diagnosis (OCPP's own, so it could slip into a runbook unnoticed).
_NAMES = [
    *(rf"(?<![A-Za-z0-9]){fault.spec.id}(?![A-Za-z0-9])" for fault in HELD_OUT),
    *(re.escape(fault.spec.name.split(" (")[0]) for fault in HELD_OUT),
    *(fault.__name__ for fault in HELD_OUT),
    r"held[-_ ]out",
    r"(?-i:\bPending\b)",  # as OCPP writes it; "pending" is an everyday word
]
NAMED = re.compile("|".join(_NAMES), re.IGNORECASE)
# Runbooks, the level-1 script and the agent (its prompt and tools are built there).
DEVELOPED = sorted(
    [
        *(ROOT / "docs" / "runbooks").glob("*.md"),
        *(ROOT / "src" / "ocpp_ops" / "level1").glob("*.py"),
        *(ROOT / "src" / "ocpp_ops" / "agent").glob("*.py"),
    ]
)
DEVELOPMENT_SCENARIOS = sorted(
    [*(ROOT / "scenarios").glob("*.yaml"), *(ROOT / "scenarios" / "dev").glob("*.yaml")]
)


def test_the_held_out_types_are_the_two_the_roadmap_names() -> None:
    assert [fault.spec.id for fault in HELD_OUT] == ["A5", "C6"]
    assert all(FAULTS[fault.spec.id] is fault for fault in HELD_OUT)
    # The guard's pattern finds what it is for.
    for text in ("fault: A5", "see C6.", "Boot never accepted", "charge never starts",
                 "ChargeNeverStarts", "held_out", "answered Pending"):  # fmt: skip
        assert NAMED.search(text), text
    assert not NAMED.search("0xA5F3 pending_commands C60 BA5")


def test_no_runbook_script_or_agent_module_names_a_held_out_type() -> None:
    assert len(DEVELOPED) > 20
    found = {
        path.name: sorted({match.group(0) for match in NAMED.finditer(path.read_text())})
        for path in DEVELOPED
    }
    assert {name: words for name, words in found.items() if words} == {}


def test_no_development_scenario_has_a_held_out_type() -> None:
    assert len(DEVELOPMENT_SCENARIOS) >= 50  # the 20 by hand (and one run aid), the 30 drawn
    held = {fault.spec.id for fault in HELD_OUT}
    for path in DEVELOPMENT_SCENARIOS:
        scenario = yaml.safe_load(path.read_text())
        assert not held & {entry["fault"] for entry in scenario["faults"]}, path.name
        assert scenario.get("kind") != "held-out", path.name
    manifest = json.loads((ROOT / "scenarios" / "dev" / "manifest.json").read_text())
    assert manifest["make_up"]["held-out"] == 0
