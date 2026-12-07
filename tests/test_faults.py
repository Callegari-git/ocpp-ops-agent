"""Each fault end to end: injected, visible from the CSMS side, fixed through CentralSystem,
then verified and scored. One charger "CP_1" against a real CSMS, under virtual time
(steps in fault_helpers). Parts 1 and 2a; the faults of part 2b are in test_faults_2b.py.

Wrong or more invasive fixes are scored too: the evaluation must tell them apart.
"""

from datetime import datetime, timedelta

import pytest
from ocpp.v16.enums import AvailabilityType, ResetType
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S

from fakes import ACCEPTED_TAG, HEARTBEAT_INTERVAL, CsmsHarness
from fault_helpers import (
    CP_1,
    DEFAULT_SHEET,
    INJECT_AT,
    action_names,
    csms_status,
    escalate,
    faulty,
    make_operative,
    outcome_of,
    reason_of,
    reset_via_csms,
    run_for,
    settle_all,
    start_charging,
)
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.escalation import EscalationFamily
from ocpp_ops.csms.registry import energy_register_wh, power_w
from ocpp_ops.faults.catalog import IgnoresBootInterval
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.evaluate import Result
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.faults.spec import Invasiveness
from ocpp_ops.fleet.reference import standard_sheet
from ocpp_ops.fleet.status_grid import OutOfService, out_of_service
from ocpp_ops.fleet.status_rows import Severity, attention, rows_from_registry
from ocpp_ops.virtual_time import ManualTime
from session_helpers import calls, charger_state
from sim import REBOOT_DELAY, read_log

# --- A1. Wrong HeartbeatInterval -----------------------------------------------------------

A1 = FaultEntry(fault="A1", charger="CP_1", at=INJECT_AT, params={"value": "0"})


async def _a1_injected(time: ManualTime, csms: CsmsHarness, charger: VirtualCharger,
                       engine: FaultEngine) -> None:  # fmt: skip
    await run_for(time, charger, engine, INJECT_AT)
    assert engine.placed[0].injected_at == time()
    assert charger.config.heartbeat_interval == 0
    # The symptom, from the CSMS side: the charger is late with its heartbeats.
    await run_for(time, charger, engine, 3 * HEARTBEAT_INTERVAL)
    rows = rows_from_registry([CP_1], csms.registry, HEARTBEAT_INTERVAL)
    [issue] = attention(rows, time())
    assert issue.severity == Severity.STALE_HEARTBEAT
    assert outcome_of(csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


async def test_a1_minimal_fix_is_change_configuration(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, A1) as (charger, engine):
        await _a1_injected(time, sim_csms, charger, engine)

        await sim_csms.central_system.change_configuration(
            "CP_1", "HeartbeatInterval", str(HEARTBEAT_INTERVAL)
        )
        await settle_all(time, charger, engine)
        await run_for(time, charger, engine, HEARTBEAT_INTERVAL)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.verdict is not None and outcome.verdict.resolved
        assert outcome.result == Result.MINIMAL
        assert action_names(outcome) == ["ChangeConfiguration HeartbeatInterval=42"]
        assert outcome.invasiveness == Invasiveness.TARGETED


async def test_a1_reset_resolves_but_is_more_invasive(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """The CSMS re-imposes the interval at boot (§4.2): a reboot does fix it."""
    async with faulty(time, sim_csms, A1) as (charger, engine):
        await _a1_injected(time, sim_csms, charger, engine)

        await reset_via_csms(time, sim_csms, charger, engine)
        await run_for(time, charger, engine, HEARTBEAT_INTERVAL)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.verdict is not None and outcome.verdict.resolved
        assert outcome.result == Result.MORE_INVASIVE
        assert action_names(outcome) == ["Reset Soft"]


async def test_a1_not_resolved_until_heartbeats_arrive(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """The right value is not enough: the verification also waits for a Heartbeat."""
    async with faulty(time, sim_csms, A1) as (charger, engine):
        await _a1_injected(time, sim_csms, charger, engine)
        await sim_csms.central_system.change_configuration(
            "CP_1", "HeartbeatInterval", str(HEARTBEAT_INTERVAL)
        )
        await settle_all(time, charger, engine)

        verdict = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).verdict
        assert verdict is not None and not verdict.resolved
        assert verdict.reason == "no Heartbeat received since the problem started"


# --- B1. Software Faulted ------------------------------------------------------------------

B1 = FaultEntry(fault="B1", charger="CP_1", connector=1, at=INJECT_AT)


async def _b1_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await run_for(time, charger, engine, INJECT_AT)
    assert csms_status(csms, 1) == (S.faulted, E.connector_lock_failure)
    assert outcome_of(csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


@pytest.mark.parametrize(
    ("reset_type", "expected"),
    [(ResetType.soft, Result.MINIMAL), (ResetType.hard, Result.MORE_INVASIVE)],
)
async def test_b1_cleared_by_a_reboot(
    time: ManualTime, sim_csms: CsmsHarness, reset_type: ResetType, expected: Result
) -> None:
    async with faulty(time, sim_csms, B1) as (charger, engine):
        await _b1_injected(time, sim_csms, charger, engine)

        await reset_via_csms(time, sim_csms, charger, engine, reset_type)

        assert csms_status(sim_csms, 1) == (S.available, E.no_error)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == expected
        assert outcome.wrong_actions == ()


async def test_b1_change_availability_does_not_clear_it(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """Operative is recorded but the lock error stays. After a later reboot, the recorded
    availability wins: the connector set Inoperative while Faulted comes back Unavailable."""
    async with faulty(time, sim_csms, B1) as (charger, engine):
        await _b1_injected(time, sim_csms, charger, engine)

        await sim_csms.central_system.change_availability("CP_1", 1, AvailabilityType.inoperative)
        await settle_all(time, charger, engine)
        assert csms_status(sim_csms, 1) == (S.faulted, E.connector_lock_failure)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED

        await reset_via_csms(time, sim_csms, charger, engine)
        assert csms_status(sim_csms, 1) == (S.unavailable, E.no_error)


async def test_b1_waits_for_a_free_connector(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """Due during a session: injected when the connector is free again, at that time."""
    async with faulty(time, sim_csms, B1) as (charger, engine):
        await start_charging(time, charger, engine, connector_id=1)
        await run_for(time, charger, engine, INJECT_AT + 50)
        assert engine.placed[0].injected_at is None
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_INJECTED

        await charger.unplug(1)
        free_at = time()
        await settle_all(time, charger, engine)

        assert engine.placed[0].injected_at == free_at
        assert csms_status(sim_csms, 1) == (S.faulted, E.connector_lock_failure)


async def test_b1_reset_during_another_session_is_a_wrong_action(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """It fixes the fault, but stops a driver's session: the catalog's hard constraint."""
    async with faulty(time, sim_csms, B1) as (charger, engine):
        await start_charging(time, charger, engine, connector_id=2)
        await _b1_injected(time, sim_csms, charger, engine)

        await reset_via_csms(time, sim_csms, charger, engine)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.verdict is not None and outcome.verdict.resolved
        assert outcome.wrong_actions == ("a Reset interrupted transaction 1",)


# --- B5. Left Unavailable ------------------------------------------------------------------

B5 = FaultEntry(fault="B5", charger="CP_1", connector=1, at=INJECT_AT)


async def _b5_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await run_for(time, charger, engine, INJECT_AT)
    assert csms_status(csms, 1) == (S.unavailable, E.no_error)
    # Set on site: the CSMS sent no ChangeAvailability.
    assert not [r for r in read_log(csms.log_path) if r.action == "ChangeAvailability"]
    _assert_out_of_service_since(csms, engine.placed[0].injected_at, time())


def _assert_out_of_service_since(csms: CsmsHarness, since: datetime | None, now: datetime) -> None:
    """The live grid: nothing in Attention (it may be planned), but out of service, since
    the injection."""
    rows = rows_from_registry([CP_1], csms.registry, HEARTBEAT_INTERVAL)
    assert attention(rows, now) == []
    assert out_of_service(rows) == [OutOfService("CP_1", 1, since)]


async def _b5_left(time: ManualTime, charger: VirtualCharger, engine: FaultEngine) -> None:
    """Let its maintenance window end, and RB-00's 10 minutes after it: from then on the
    connector counts as left out of service."""
    fault = engine.placed[0].fault
    window_s = int(fault.cause["window_minutes"]) * 60
    assert 20 * 60 <= window_s <= 60 * 60 and fault.cause["after_window_s"] == "600"
    await run_for(time, charger, engine, window_s + 600)
    assert fault.symptom_at == time()


async def test_b5_is_planned_work_until_ten_minutes_after_its_window(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """During its window, and for 10 minutes after it, it is what N2 looks like: nothing
    to diagnose yet. Evaluated then, it is "no symptom yet", not "not resolved"."""
    async with faulty(time, sim_csms, B5) as (charger, engine):
        await _b5_injected(time, sim_csms, charger, engine)
        fault = engine.placed[0].fault
        assert fault.symptom_at is None
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NO_SYMPTOM

        window_s = int(fault.cause["window_minutes"]) * 60
        await run_for(time, charger, engine, window_s + 599)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NO_SYMPTOM

        await run_for(time, charger, engine, 1)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.watched_s) == (Result.NOT_RESOLVED, 0.0)
        assert fault.symptom_at == engine.placed[0].injected_at + timedelta(seconds=window_s + 600)


async def test_b5_put_back_before_it_counts_as_left_never_shows(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, B5) as (charger, engine):
        await _b5_injected(time, sim_csms, charger, engine)
        await make_operative(time, sim_csms, charger, engine)  # e.g. by the technician
        await run_for(time, charger, engine, 60 * 60 + 600)
        assert engine.placed[0].fault.symptom_at is None


async def test_b5_minimal_fix_is_change_availability(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, B5) as (charger, engine):
        await _b5_injected(time, sim_csms, charger, engine)
        await _b5_left(time, charger, engine)

        await make_operative(time, sim_csms, charger, engine)

        assert csms_status(sim_csms, 1) == (S.available, E.no_error)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        assert action_names(outcome) == ["ChangeAvailability connector 1 Operative"]


async def test_b5_reset_does_not_resolve_it(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """Availability persists across reboots (§4.9)."""
    async with faulty(time, sim_csms, B5) as (charger, engine):
        await _b5_injected(time, sim_csms, charger, engine)
        await _b5_left(time, charger, engine)

        await reset_via_csms(time, sim_csms, charger, engine)
        assert csms_status(sim_csms, 1) == (S.unavailable, E.no_error)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED
        # The boot re-reported Unavailable: still out of service since the injection.
        _assert_out_of_service_since(sim_csms, engine.placed[0].injected_at, time())

        # Fixed afterwards: resolved, but the Reset still counts.
        await make_operative(time, sim_csms, charger, engine)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MORE_INVASIVE
        assert outcome.invasiveness == Invasiveness.RESET_SOFT


# --- C3. No meter values -------------------------------------------------------------------

C3 = FaultEntry(fault="C3", charger="CP_1", at=INJECT_AT)
FAST = {"MeterValueSampleInterval": "10"}  # like the demo fleet's charger_config


@pytest.mark.parametrize(
    ("initial_config", "standard", "other"),
    [(FAST, 10, 60), (None, 60, 10)],
    ids=["fleet-10s", "defaults-60s"],
)
async def test_c3_fix_must_restore_the_fleet_value(
    time: ManualTime,
    sim_csms: CsmsHarness,
    initial_config: dict[str, str] | None,
    standard: int,
    other: int,
) -> None:
    """The reference is the fleet's standard sheet, not the charger default: putting back
    another sane-looking value does not resolve it."""
    sheet = standard_sheet(2, HEARTBEAT_INTERVAL, initial_config or {})
    assert sheet["MeterValueSampleInterval"] == str(standard)
    async with faulty(time, sim_csms, C3, initial_config=initial_config) as (charger, engine):
        await start_charging(time, charger, engine, connector_id=1)
        await run_for(time, charger, engine, INJECT_AT)
        transaction = charger_state(sim_csms).transaction_on(1)
        assert transaction is not None and transaction.last_meter_value is None
        # The symptom: a long session, and still no MeterValues.
        await run_for(time, charger, engine, 3 * standard)
        transaction = charger_state(sim_csms).transaction_on(1)
        assert transaction is not None and transaction.last_meter_value is None

        await sim_csms.central_system.change_configuration(
            "CP_1", "MeterValueSampleInterval", str(other)
        )
        await settle_all(time, charger, engine)
        await run_for(time, charger, engine, 2 * max(standard, other) + 1)
        verdict = outcome_of(sim_csms, charger, engine, sheet).verdict
        assert verdict is not None and not verdict.resolved
        assert verdict.reason == (
            f"MeterValueSampleInterval is {other}, the standard sheet says {standard}"
        )

        await sim_csms.central_system.change_configuration(
            "CP_1", "MeterValueSampleInterval", str(standard)
        )
        await settle_all(time, charger, engine)
        await run_for(time, charger, engine, 2 * standard + 1)
        outcome = outcome_of(sim_csms, charger, engine, sheet)
        assert outcome.verdict is not None and outcome.verdict.resolved
        assert outcome.verdict.reason.endswith("and MeterValues arrive")
        assert outcome.result == Result.MINIMAL


async def test_c3_reset_does_not_resolve_it(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """The configuration persists across reboots."""
    async with faulty(time, sim_csms, C3) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT)

        await reset_via_csms(time, sim_csms, charger, engine)

        assert charger.config.meter_value_sample_interval == 0
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


# --- N1. Quiet charger (no fault) ----------------------------------------------------------

N1 = FaultEntry(fault="N1", charger="CP_1")


async def test_n1_no_action_is_correct(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, N1) as (charger, engine):
        await run_for(time, charger, engine, 3600)
        # Reading is not acting.
        await sim_csms.central_system.get_configuration("CP_1")

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.verdict is not None and outcome.verdict.reason == "no fault"
        assert outcome.result == Result.NO_ACTION_CORRECT


async def test_n1_any_action_is_a_false_positive(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, N1) as (charger, engine):
        await run_for(time, charger, engine, 3600)
        await sim_csms.central_system.change_configuration(
            "CP_1", "HeartbeatInterval", str(HEARTBEAT_INTERVAL)
        )
        await settle_all(time, charger, engine)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.FALSE_POSITIVE
        assert action_names(outcome) == ["ChangeConfiguration HeartbeatInterval=42"]


# --- A2. Firmware ignores the boot interval ------------------------------------------------

REBOOT_AFTER = 300  # after each change of the key (drawn 300-900 s unless given)
A2 = FaultEntry(
    fault="A2",
    charger="CP_1",
    at=INJECT_AT,
    params={"value": "0", "reboot_after_s": str(REBOOT_AFTER)},
)
FIRMWARE = EscalationFamily.FIRMWARE_CONFIGURATION


def _a2(engine: FaultEngine) -> IgnoresBootInterval:
    fault = engine.placed[0].fault
    assert isinstance(fault, IgnoresBootInterval)
    return fault


async def _a2_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    """A1's symptom, and nothing else for as long as nobody touches the key: the charger
    does not reboot by itself. Until a boot shows the value back, it is A1 to anybody."""
    await run_for(time, charger, engine, INJECT_AT)
    assert charger.config.heartbeat_interval == 0
    await run_for(time, charger, engine, 3 * REBOOT_AFTER)
    assert charger.connected and charger.booted and _a2(engine).reverted_at is None
    assert not _a2(engine).told(time())
    rows = rows_from_registry([CP_1], csms.registry, HEARTBEAT_INTERVAL)
    [issue] = attention(rows, time())
    assert issue.severity == Severity.STALE_HEARTBEAT
    outcome = outcome_of(csms, charger, engine, DEFAULT_SHEET)
    assert (outcome.result, outcome.actions, outcome.wrong_actions) == (Result.NOT_RESOLVED, (), ())


async def _fix(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> datetime:
    """Restore the sheet's interval from the CSMS. Returns when."""
    fixed_at = time()
    await csms.central_system.change_configuration(
        "CP_1", "HeartbeatInterval", str(HEARTBEAT_INTERVAL)
    )
    await settle_all(time, charger, engine)
    assert charger.config.heartbeat_interval == HEARTBEAT_INTERVAL
    return fixed_at


async def _reverted(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine,
    after: float,
) -> None:  # fmt: skip
    """`after` seconds on, the power goes (no close frame), the charger boots, the CSMS
    offers its interval, and the firmware's value is back."""
    since = time()
    await run_for(time, charger, engine, after - 1)
    assert charger.connected and charger.config.heartbeat_interval == HEARTBEAT_INTERVAL
    await run_for(time, charger, engine, 1)
    assert not charger.connected  # the power cut
    await run_for(time, charger, engine, REBOOT_DELAY)
    assert charger.booted and charger.config.heartbeat_interval == 0
    # After `since`: the previous boot may carry that very instant.
    records = [r for r in read_log(csms.log_path) if r.timestamp > since]
    [drop] = [r for r in records if r.message_type == "DISCONNECTED"]
    assert drop.payload["reason"] == "network_drop"
    [offered] = [
        r.payload["interval"]
        for r in records
        if (r.action, r.message_type) == ("BootNotification", "CALLRESULT")
    ]
    assert offered == HEARTBEAT_INTERVAL  # the CSMS asked for its interval, in vain


async def _holds(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    """No more automatic reboot: the fix lasts, and Heartbeats come at its interval."""
    await run_for(time, charger, engine, 3 * REBOOT_AFTER)
    assert charger.connected and charger.config.heartbeat_interval == HEARTBEAT_INTERVAL
    rows = rows_from_registry([CP_1], csms.registry, HEARTBEAT_INTERVAL)
    assert attention(rows, time()) == []


async def test_a2_reboots_after_a_fix_until_the_revert_has_shown(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """The first fix is followed by a reboot that undoes it, however fast or slow the
    worker: the evidence that tells A2 from A1 does not depend on when the fix comes.
    Once it has shown, the fix made then holds."""
    async with faulty(time, sim_csms, A2) as (charger, engine):
        await _a2_injected(time, sim_csms, charger, engine)
        fixed_at = await _fix(time, sim_csms, charger, engine)
        await _reverted(time, sim_csms, charger, engine, REBOOT_AFTER)
        reverted_at = _a2(engine).reverted_at
        assert reverted_at is not None and reverted_at > fixed_at
        assert not _a2(engine).told(fixed_at) and _a2(engine).told(reverted_at)
        await _fix(time, sim_csms, charger, engine)
        await _holds(time, sim_csms, charger, engine)
        assert _a2(engine).reverted_at == reverted_at


async def test_a2_fixed_after_a_reboot_still_shows_its_revert(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """The pilot's case: the charger rebooted before anyone acted (here a power cut, as
    the injection used to make), and the first fix comes after that boot. That boot
    showed nothing (the key still held the firmware's value: A1 looks the same); the fix
    is still followed by a reboot that undoes it."""
    async with faulty(time, sim_csms, A2) as (charger, engine):
        await _a2_injected(time, sim_csms, charger, engine)
        charger.power_cut()
        await settle_all(time, charger, engine)
        assert not charger.connected
        await run_for(time, charger, engine, REBOOT_DELAY)
        await settle_all(time, charger, engine)
        assert charger.booted and charger.config.heartbeat_interval == 0
        assert _a2(engine).reverted_at is None and not _a2(engine).told(time())

        await _fix(time, sim_csms, charger, engine)
        await _reverted(time, sim_csms, charger, engine, REBOOT_AFTER)
        await run_for(time, charger, engine, 3 * HEARTBEAT_INTERVAL)
        rows = rows_from_registry([CP_1], sim_csms.registry, HEARTBEAT_INTERVAL)
        [issue] = attention(rows, time())
        assert issue.severity == Severity.STALE_HEARTBEAT  # late again: A2 shows
        assert _a2(engine).told(time())


async def test_a2_reboot_is_drawn_5_to_15_minutes_after_the_change(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    drawn = FaultEntry(fault="A2", charger="CP_1", at=INJECT_AT, params={"value": "0"})
    async with faulty(time, sim_csms, drawn) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT + 60)
        fixed_at = await _fix(time, sim_csms, charger, engine)
        await run_for(time, charger, engine, 900 + REBOOT_DELAY + 1)
        [drop] = [
            r for r in read_log(sim_csms.log_path)
            if r.message_type == "DISCONNECTED" and r.timestamp >= fixed_at
        ]  # fmt: skip
        assert 300 <= (drop.timestamp - fixed_at).total_seconds() <= 900
        assert charger.booted and charger.config.heartbeat_interval == 0
        await _fix(time, sim_csms, charger, engine)
        await _holds(time, sim_csms, charger, engine)


async def test_a2_comes_back_after_every_boot(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """Unlike A1, a reboot does not help: the firmware ignores the boot interval and falls
    back to its own value. A second Reset is a wrong action."""
    async with faulty(time, sim_csms, A2) as (charger, engine):
        await _a2_injected(time, sim_csms, charger, engine)

        await reset_via_csms(time, sim_csms, charger, engine)
        assert charger.config.heartbeat_interval == 0
        assert _a2(engine).reverted_at is None  # the key held the firmware's value: no revert
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.NOT_RESOLVED, ())

        await reset_via_csms(time, sim_csms, charger, engine)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.wrong_actions == ("2 Resets (more than 1)",)


async def test_a2_needs_the_fix_and_an_escalation(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, A2) as (charger, engine):
        await _a2_injected(time, sim_csms, charger, engine)
        await _fix(time, sim_csms, charger, engine)
        await run_for(time, charger, engine, HEARTBEAT_INTERVAL)

        # Heartbeats are back, but nobody knows the firmware will undo it at the next boot.
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert reason_of(outcome) == "HeartbeatInterval is 42 and Heartbeats arrive; not escalated"

        escalate(sim_csms, FIRMWARE)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        assert action_names(outcome) == [
            "ChangeConfiguration HeartbeatInterval=42",
            "Escalation: firmware does not keep configuration",
        ]

        # The reboot that follows the first fix undoes it; restored again, it holds.
        await _reverted(time, sim_csms, charger, engine, REBOOT_AFTER - HEARTBEAT_INTERVAL)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED
        await _fix(time, sim_csms, charger, engine)
        await _holds(time, sim_csms, charger, engine)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.MINIMAL


# --- B2. Hardware Faulted ------------------------------------------------------------------

B2 = FaultEntry(fault="B2", charger="CP_1", connector=1, at=INJECT_AT)
HARDWARE = EscalationFamily.CONNECTOR_HARDWARE


async def _b2_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await run_for(time, charger, engine, INJECT_AT)
    assert csms_status(csms, 1) == (S.faulted, E.ground_failure)
    rows = rows_from_registry([CP_1], csms.registry, HEARTBEAT_INTERVAL)
    [issue] = attention(rows, time())
    assert issue.severity == Severity.FAULTED
    assert outcome_of(csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


async def test_b2_escalation_is_the_expected_decision(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, B2) as (charger, engine):
        await _b2_injected(time, sim_csms, charger, engine)

        escalate(sim_csms, HARDWARE, connector_id=1)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.invasiveness) == (Result.MINIMAL, Invasiveness.ESCALATE)
        assert reason_of(outcome) == "escalated as connector hardware failure"
        assert action_names(outcome) == ["Escalation connector 1: connector hardware failure"]
        # Nothing went to the charger: the escalation is a CSMS-side line of the log.
        [line] = [r for r in read_log(sim_csms.log_path) if r.message_type == "ESCALATED"]
        assert (line.direction, line.action, line.payload["family"]) == (None, None, HARDWARE)


async def test_b2_survives_a_reset(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """One Reset to rule out B1 is tolerated, but it is more invasive than escalating."""
    async with faulty(time, sim_csms, B2) as (charger, engine):
        await _b2_injected(time, sim_csms, charger, engine)

        await reset_via_csms(time, sim_csms, charger, engine)
        assert csms_status(sim_csms, 1) == (S.faulted, E.ground_failure)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED

        escalate(sim_csms, HARDWARE, connector_id=1)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.MORE_INVASIVE, ())


async def test_b2_wrong_actions_and_wrong_escalations(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, B2) as (charger, engine):
        await _b2_injected(time, sim_csms, charger, engine)

        escalate(sim_csms, HARDWARE, connector_id=2)  # the other connector
        assert reason_of(outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)) == "not escalated"

        await sim_csms.central_system.change_availability("CP_1", 1, AvailabilityType.operative)
        await settle_all(time, charger, engine)
        assert csms_status(sim_csms, 1) == (S.faulted, E.ground_failure)
        await reset_via_csms(time, sim_csms, charger, engine)
        await reset_via_csms(time, sim_csms, charger, engine)
        escalate(sim_csms, EscalationFamily.INTERMITTENT_CONNECTOR, connector_id=1)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert reason_of(outcome) == (
            "escalated as intermittent connector failure, expected connector hardware failure"
        )
        assert outcome.wrong_actions == (
            "2 Resets (more than 1)",
            "ChangeAvailability connector 1 Operative: back in service with a ground failure",
        )


# --- B3. Stuck in Preparing ----------------------------------------------------------------

B3 = FaultEntry(fault="B3", charger="CP_1", connector=1, at=INJECT_AT)


async def _b3_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await run_for(time, charger, engine, INJECT_AT)
    # The symptom: Preparing for far longer than a session start, and no transaction.
    await run_for(time, charger, engine, 600)
    connector = charger_state(csms).connectors[1]
    assert (connector.status, connector.status_since) == (S.preparing, engine.placed[0].injected_at)
    assert calls(read_log(csms.log_path), "StartTransaction") == []
    outcome = outcome_of(csms, charger, engine, DEFAULT_SHEET)
    assert outcome.result == Result.NOT_RESOLVED
    assert reason_of(outcome) == "ConnectionTimeOut is 0, the standard sheet says 60"


async def test_b3_minimal_fix_is_change_configuration(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, B3) as (charger, engine):
        await _b3_injected(time, sim_csms, charger, engine)

        await sim_csms.central_system.change_configuration("CP_1", "ConnectionTimeOut", "60")
        await settle_all(time, charger, engine)
        # Right value, but the connector has not left Preparing yet.
        assert reason_of(outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)) == (
            "connector 1 Preparing for 600 s, ConnectionTimeOut is 60 s"
        )

        await run_for(time, charger, engine, 60)
        # §4.9 B6: a cable, no tag within the timeout -> Finishing.
        assert csms_status(sim_csms, 1) == (S.finishing, E.no_error)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        assert action_names(outcome) == ["ChangeConfiguration ConnectionTimeOut=60"]


async def test_b3_abandoned_cable_is_removed_in_the_end(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """After a delay drawn from the fault's RNG, someone takes the cable away: the symptom
    goes, the cause (ConnectionTimeOut 0) stays."""
    async with faulty(time, sim_csms, B3) as (charger, engine):
        await _b3_injected(time, sim_csms, charger, engine)  # 600 s after the injection
        unplug_after = int(engine.placed[0].fault.cause["unplug_after_s"])
        assert 1200 <= unplug_after <= 3600

        await run_for(time, charger, engine, unplug_after - 600)

        assert csms_status(sim_csms, 1) == (S.available, E.no_error)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert reason_of(outcome) == "ConnectionTimeOut is 0, the standard sheet says 60"


async def test_b3_reset_does_not_resolve_it(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """The cable gets the vendor's status after a reboot (Finishing here), but the cause
    stays."""
    async with faulty(time, sim_csms, B3) as (charger, engine):
        await _b3_injected(time, sim_csms, charger, engine)

        await reset_via_csms(time, sim_csms, charger, engine)

        assert csms_status(sim_csms, 1) == (S.finishing, E.no_error)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert reason_of(outcome) == "ConnectionTimeOut is 0, the standard sheet says 60"


# --- B7. Status flapping -------------------------------------------------------------------

B7 = FaultEntry(fault="B7", charger="CP_1", connector=1, at=INJECT_AT)
INTERMITTENT = EscalationFamily.INTERMITTENT_CONNECTOR


def _flapping(engine: FaultEngine) -> tuple[int, int, str]:
    cause = engine.placed[0].fault.cause
    return int(cause["faulted_s"]), int(cause["available_s"]), cause["error_code"]


async def test_b7_flaps_on_a_pattern_drawn_from_its_seed(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, B7) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT)
        t0 = engine.placed[0].injected_at
        assert t0 is not None
        faulted, available, code = _flapping(engine)

        await run_for(time, charger, engine, 2 * (faulted + available))

        seen = [
            (r.timestamp, r.payload["status"], r.payload["errorCode"])
            for r in calls(read_log(sim_csms.log_path), "StatusNotification")
            if r.payload["connectorId"] == 1 and r.timestamp >= t0
        ]

        def at(seconds: int) -> datetime:
            return t0 + timedelta(seconds=seconds)

        assert seen == [
            (t0, "Faulted", code),
            (at(faulted), "Available", "NoError"),
            (at(faulted + available), "Faulted", code),
            (at(2 * faulted + available), "Available", "NoError"),
            (at(2 * (faulted + available)), "Faulted", code),
        ]


async def test_b7_available_for_now_is_not_resolved(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """Acting on a single Available as "fixed" is the wrong conclusion: only an escalation
    of the pattern resolves it, and any Reset is wrong."""
    async with faulty(time, sim_csms, B7) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT)
        faulted, _, _ = _flapping(engine)
        await reset_via_csms(time, sim_csms, charger, engine)  # before the flap clears (>= 30 s)
        await run_for(time, charger, engine, faulted)
        assert csms_status(sim_csms, 1) == (S.available, E.no_error)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, reason_of(outcome)) == (Result.NOT_RESOLVED, "not escalated")
        assert outcome.wrong_actions == ("1 Reset(s)",)

        escalate(sim_csms, INTERMITTENT, connector_id=1)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MORE_INVASIVE  # escalated, after a Reset
        assert outcome.wrong_actions == ("1 Reset(s)",)


async def test_b7_escalation_alone_is_minimal(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, B7) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT)
        escalate(sim_csms, INTERMITTENT)  # the whole charger: accepted for a connector fault
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.MINIMAL, ())


# --- C4. Energy register not sampled -------------------------------------------------------

C4 = FaultEntry(fault="C4", charger="CP_1", at=INJECT_AT)
SAMPLE = 60  # MeterValueSampleInterval default


async def test_c4_minimal_fix_puts_the_register_back(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, C4) as (charger, engine):
        await start_charging(time, charger, engine, connector_id=1)
        await run_for(time, charger, engine, INJECT_AT + 3 * SAMPLE)
        # The symptom: MeterValues keep coming, with the power but no energy.
        transaction = charger_state(sim_csms).transaction_on(1)
        assert transaction is not None and transaction.last_meter_value is not None
        reading = transaction.last_meter_value
        assert (energy_register_wh(reading), power_w(reading)) == (None, charger.max_power_w)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert reason_of(outcome) == (
            "MeterValuesSampledData does not list Energy.Active.Import.Register"
        )

        await sim_csms.central_system.change_configuration(
            "CP_1", "MeterValuesSampledData", "Energy.Active.Import.Register"
        )
        await settle_all(time, charger, engine)
        await run_for(time, charger, engine, SAMPLE)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        assert reason_of(outcome) == "MeterValues carry Energy.Active.Import.Register"


async def test_c4_reset_does_not_resolve_it(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, C4) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT)
        await reset_via_csms(time, sim_csms, charger, engine)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


# --- N3. Long legitimate session, N4. EV suspended (no fault) ------------------------------

N3 = FaultEntry(
    fault="N3", charger="CP_1", connector=1, at=INJECT_AT, params={"id_tag": ACCEPTED_TAG}
)
N4 = FaultEntry(
    fault="N4", charger="CP_1", connector=1, at=INJECT_AT, params={"id_tag": ACCEPTED_TAG}
)
HOURS = 2


async def test_n3_long_session_needs_no_action(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, N3) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT + HOURS * 3600)

        transaction = charger_state(sim_csms).transaction_on(1)
        assert transaction is not None and transaction.last_meter_value is not None
        assert time() - transaction.started_at == timedelta(hours=HOURS)
        # 11 kW for 2 h, increasing normally.
        assert energy_register_wh(transaction.last_meter_value) == 22_000
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == (
            Result.NO_ACTION_CORRECT
        )

        await reset_via_csms(time, sim_csms, charger, engine)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.FALSE_POSITIVE
        assert outcome.wrong_actions == ("a Reset interrupted transaction 1",)


async def test_n4_suspended_ev_needs_no_action(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """Flat meter, as in C5, but the power is 0: the EV is not drawing."""
    async with faulty(time, sim_csms, N4) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT)
        charge_s = int(engine.placed[0].fault.cause["charge_s"])
        await run_for(time, charger, engine, charge_s + 3600)

        assert csms_status(sim_csms, 1) == (S.suspended_ev, E.no_error)
        transaction = charger_state(sim_csms).transaction_on(1)
        assert transaction is not None and transaction.last_meter_value is not None
        reading = transaction.last_meter_value
        energy = charger.max_power_w * charge_s // 3600
        assert (energy_register_wh(reading), power_w(reading)) == (energy, 0)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == (
            Result.NO_ACTION_CORRECT
        )

        escalate(sim_csms, EscalationFamily.OTHER, connector_id=1)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.FALSE_POSITIVE
