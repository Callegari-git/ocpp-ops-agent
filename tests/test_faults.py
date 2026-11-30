"""Each fault end to end: injected, visible from the CSMS side, fixed through CentralSystem,
then verified and scored. One charger "CP_1" against a real CSMS, under virtual time.

Wrong or more invasive fixes are scored too: the evaluation must tell them apart.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta

import pytest
from ocpp.v16.enums import AuthorizationStatus, AvailabilityType, ResetType
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S

from fakes import ACCEPTED_TAG, HEARTBEAT_INTERVAL, CsmsHarness, wait_until
from manual_time import ManualTime
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.escalation import EscalationFamily
from ocpp_ops.csms.registry import energy_register_wh, power_w
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.evaluate import Outcome, Result, evaluate
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.faults.spec import Invasiveness
from ocpp_ops.fleet.config import ChargerSpec
from ocpp_ops.fleet.reference import standard_sheet
from ocpp_ops.fleet.status_grid import OutOfService, out_of_service
from ocpp_ops.fleet.status_rows import Severity, attention, rows_from_registry
from session_helpers import boot, calls, charger_state
from sim import REBOOT_DELAY, connection_timers, make_charger, read_log, running

INJECT_AT = 10  # seconds after the engine starts
DEFAULT_SHEET = standard_sheet(2, HEARTBEAT_INTERVAL, {})
CP_1 = ChargerSpec(id="CP_1", vendor="V", model="M", connectors=2, max_power_w=11_000)

# --- Helpers -----------------------------------------------------------------------------


def _timers(charger: VirtualCharger, engine: FaultEngine) -> int:
    """Timers expected once everything has settled: heartbeat, meter sampling,
    ConnectionTimeOut, and faults sleeping (until their time, or between two steps)."""
    heartbeat = 1 if charger.booted and charger.config.heartbeat_interval > 0 else 0
    sampling = charger.active_transactions if charger.config.meter_value_sample_interval else 0
    return heartbeat + sampling + connection_timers(charger) + engine.timers


async def _settle(time: ManualTime, charger: VirtualCharger, engine: FaultEngine) -> None:
    await wait_until(
        lambda: (
            charger.queued_messages == 0
            and engine.injecting == 0
            and time.sleeper_count == _timers(charger, engine)
        )
    )


async def _run_for(
    time: ManualTime, charger: VirtualCharger, engine: FaultEngine, seconds: float
) -> None:
    """Let `seconds` of virtual time pass, one timer at a time."""
    until = time() + timedelta(seconds=seconds)
    while (deadline := time.next_deadline) is not None and deadline <= until:
        time.advance_to_next()
        await _settle(time, charger, engine)
    time.current = until  # nothing is due before it: safe to jump


@asynccontextmanager
async def _faulty(
    time: ManualTime,
    csms: CsmsHarness,
    *entries: FaultEntry,
    initial_config: dict[str, str] | None = None,
) -> AsyncIterator[tuple[VirtualCharger, FaultEngine]]:
    """A booted charger with the fault engine started (faults due at their `at`)."""
    engine = FaultEngine(entries, seed=0, now=time, sleep=time.sleep)
    charger = make_charger(csms.url, time, hooks=engine, initial_config=initial_config)
    async with running(charger, csms):
        await boot(time, csms, charger)
        task = asyncio.create_task(engine.run({charger.id: charger}))
        await wait_until(lambda: engine.timers == sum(1 for e in entries if e.at > 0))
        try:
            yield charger, engine
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def _outcome(
    csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine, sheet: dict[str, str]
) -> Outcome:
    [outcome] = evaluate(
        engine,
        {charger.id: charger},
        csms.registry,
        {charger.id: sheet},
        read_log(csms.log_path),
        csms.clock(),
    )
    return outcome


async def _reset(
    time: ManualTime,
    csms: CsmsHarness,
    charger: VirtualCharger,
    engine: FaultEngine,
    reset_type: ResetType = ResetType.soft,
) -> None:
    """Reset through the CSMS, then the reboot, the boot and its statuses."""
    result = await csms.central_system.reset("CP_1", reset_type)
    assert result.status.value == "Accepted"
    await wait_until(lambda: not charger.connected and time.sleeper_count == 1 + engine.timers)
    assert time.advance_to_next() == REBOOT_DELAY
    await wait_until(lambda: charger.booted)
    await _settle(time, charger, engine)


async def _start_session(
    time: ManualTime, charger: VirtualCharger, engine: FaultEngine, connector_id: int
) -> None:
    await charger.plug_in(connector_id)
    assert await charger.authorize(connector_id, ACCEPTED_TAG) == AuthorizationStatus.accepted
    await charger.start(connector_id)
    await _settle(time, charger, engine)


async def _make_operative(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    """ChangeAvailability Operative on connector 1. The charger changes the status after
    answering, in a session task: wait for its StatusNotification, then for the timers."""
    await csms.central_system.change_availability("CP_1", 1, AvailabilityType.operative)
    await wait_until(lambda: _csms_status(csms, 1)[0] == S.available)
    await _settle(time, charger, engine)


def _csms_status(csms: CsmsHarness, connector_id: int) -> tuple[S | None, E | None]:
    connector = charger_state(csms).connectors[connector_id]
    return connector.status, connector.error_code


def _actions(outcome: Outcome) -> list[str]:
    return [action.description for action in outcome.actions]


def _escalate(csms: CsmsHarness, family: EscalationFamily, connector_id: int | None = None) -> None:
    csms.central_system.escalate("CP_1", family, "seen from the CSMS: see the log", connector_id)


def _reason(outcome: Outcome) -> str:
    assert outcome.verdict is not None
    return outcome.verdict.reason


# --- A1. Wrong HeartbeatInterval -----------------------------------------------------------

A1 = FaultEntry(fault="A1", charger="CP_1", at=INJECT_AT, params={"value": "0"})


async def _a1_injected(time: ManualTime, csms: CsmsHarness, charger: VirtualCharger,
                       engine: FaultEngine) -> None:  # fmt: skip
    await _run_for(time, charger, engine, INJECT_AT)
    assert engine.placed[0].injected_at == time()
    assert charger.config.heartbeat_interval == 0
    # The symptom, from the CSMS side: the charger is late with its heartbeats.
    await _run_for(time, charger, engine, 3 * HEARTBEAT_INTERVAL)
    rows = rows_from_registry([CP_1], csms.registry, HEARTBEAT_INTERVAL)
    [issue] = attention(rows, time())
    assert issue.severity == Severity.STALE_HEARTBEAT
    assert _outcome(csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


async def test_a1_minimal_fix_is_change_configuration(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with _faulty(time, sim_csms, A1) as (charger, engine):
        await _a1_injected(time, sim_csms, charger, engine)

        await sim_csms.central_system.change_configuration(
            "CP_1", "HeartbeatInterval", str(HEARTBEAT_INTERVAL)
        )
        await _settle(time, charger, engine)
        await _run_for(time, charger, engine, HEARTBEAT_INTERVAL)

        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.verdict is not None and outcome.verdict.resolved
        assert outcome.result == Result.MINIMAL
        assert _actions(outcome) == ["ChangeConfiguration HeartbeatInterval=42"]
        assert outcome.invasiveness == Invasiveness.TARGETED


async def test_a1_reset_resolves_but_is_more_invasive(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """The CSMS re-imposes the interval at boot (§4.2): a reboot does fix it."""
    async with _faulty(time, sim_csms, A1) as (charger, engine):
        await _a1_injected(time, sim_csms, charger, engine)

        await _reset(time, sim_csms, charger, engine)
        await _run_for(time, charger, engine, HEARTBEAT_INTERVAL)

        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.verdict is not None and outcome.verdict.resolved
        assert outcome.result == Result.MORE_INVASIVE
        assert _actions(outcome) == ["Reset Soft"]


async def test_a1_not_resolved_until_heartbeats_arrive(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """The right value is not enough: the verification also waits for a Heartbeat."""
    async with _faulty(time, sim_csms, A1) as (charger, engine):
        await _a1_injected(time, sim_csms, charger, engine)
        await sim_csms.central_system.change_configuration(
            "CP_1", "HeartbeatInterval", str(HEARTBEAT_INTERVAL)
        )
        await _settle(time, charger, engine)

        verdict = _outcome(sim_csms, charger, engine, DEFAULT_SHEET).verdict
        assert verdict is not None and not verdict.resolved
        assert verdict.reason == "no Heartbeat received since the problem started"


# --- B1. Software Faulted ------------------------------------------------------------------

B1 = FaultEntry(fault="B1", charger="CP_1", connector=1, at=INJECT_AT)


async def _b1_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await _run_for(time, charger, engine, INJECT_AT)
    assert _csms_status(csms, 1) == (S.faulted, E.connector_lock_failure)
    assert _outcome(csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


@pytest.mark.parametrize(
    ("reset_type", "expected"),
    [(ResetType.soft, Result.MINIMAL), (ResetType.hard, Result.MORE_INVASIVE)],
)
async def test_b1_cleared_by_a_reboot(
    time: ManualTime, sim_csms: CsmsHarness, reset_type: ResetType, expected: Result
) -> None:
    async with _faulty(time, sim_csms, B1) as (charger, engine):
        await _b1_injected(time, sim_csms, charger, engine)

        await _reset(time, sim_csms, charger, engine, reset_type)

        assert _csms_status(sim_csms, 1) == (S.available, E.no_error)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == expected
        assert outcome.wrong_actions == ()


async def test_b1_change_availability_does_not_clear_it(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """Operative is recorded but the lock error stays. After a later reboot, the recorded
    availability wins: the connector set Inoperative while Faulted comes back Unavailable."""
    async with _faulty(time, sim_csms, B1) as (charger, engine):
        await _b1_injected(time, sim_csms, charger, engine)

        await sim_csms.central_system.change_availability("CP_1", 1, AvailabilityType.inoperative)
        await _settle(time, charger, engine)
        assert _csms_status(sim_csms, 1) == (S.faulted, E.connector_lock_failure)
        assert _outcome(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED

        await _reset(time, sim_csms, charger, engine)
        assert _csms_status(sim_csms, 1) == (S.unavailable, E.no_error)


async def test_b1_waits_for_a_free_connector(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """Due during a session: injected when the connector is free again, at that time."""
    async with _faulty(time, sim_csms, B1) as (charger, engine):
        await _start_session(time, charger, engine, connector_id=1)
        await _run_for(time, charger, engine, INJECT_AT + 50)
        assert engine.placed[0].injected_at is None
        assert _outcome(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_INJECTED

        await charger.unplug(1)
        free_at = time()
        await _settle(time, charger, engine)

        assert engine.placed[0].injected_at == free_at
        assert _csms_status(sim_csms, 1) == (S.faulted, E.connector_lock_failure)


async def test_b1_reset_during_another_session_is_a_wrong_action(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """It fixes the fault, but stops a driver's session: the catalog's hard constraint."""
    async with _faulty(time, sim_csms, B1) as (charger, engine):
        await _start_session(time, charger, engine, connector_id=2)
        await _b1_injected(time, sim_csms, charger, engine)

        await _reset(time, sim_csms, charger, engine)

        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.verdict is not None and outcome.verdict.resolved
        assert outcome.wrong_actions == ("a Reset interrupted transaction 1",)


# --- B5. Left Unavailable ------------------------------------------------------------------

B5 = FaultEntry(fault="B5", charger="CP_1", connector=1, at=INJECT_AT)


async def _b5_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await _run_for(time, charger, engine, INJECT_AT)
    assert _csms_status(csms, 1) == (S.unavailable, E.no_error)
    # Set on site: the CSMS sent no ChangeAvailability.
    assert not [r for r in read_log(csms.log_path) if r.action == "ChangeAvailability"]
    _assert_out_of_service_since(csms, engine.placed[0].injected_at, time())


def _assert_out_of_service_since(csms: CsmsHarness, since: datetime | None, now: datetime) -> None:
    """The live grid: nothing in Attention (it may be planned), but out of service, since
    the injection."""
    rows = rows_from_registry([CP_1], csms.registry, HEARTBEAT_INTERVAL)
    assert attention(rows, now) == []
    assert out_of_service(rows) == [OutOfService("CP_1", 1, since)]


async def test_b5_minimal_fix_is_change_availability(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with _faulty(time, sim_csms, B5) as (charger, engine):
        await _b5_injected(time, sim_csms, charger, engine)

        await _make_operative(time, sim_csms, charger, engine)

        assert _csms_status(sim_csms, 1) == (S.available, E.no_error)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        assert _actions(outcome) == ["ChangeAvailability connector 1 Operative"]


async def test_b5_reset_does_not_resolve_it(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """Availability persists across reboots (§4.9)."""
    async with _faulty(time, sim_csms, B5) as (charger, engine):
        await _b5_injected(time, sim_csms, charger, engine)

        await _reset(time, sim_csms, charger, engine)
        assert _csms_status(sim_csms, 1) == (S.unavailable, E.no_error)
        assert _outcome(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED
        # The boot re-reported Unavailable: still out of service since the injection.
        _assert_out_of_service_since(sim_csms, engine.placed[0].injected_at, time())

        # Fixed afterwards: resolved, but the Reset still counts.
        await _make_operative(time, sim_csms, charger, engine)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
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
    async with _faulty(time, sim_csms, C3, initial_config=initial_config) as (charger, engine):
        await _start_session(time, charger, engine, connector_id=1)
        await _run_for(time, charger, engine, INJECT_AT)
        transaction = charger_state(sim_csms).transaction_on(1)
        assert transaction is not None and transaction.last_meter_value is None
        # The symptom: a long session, and still no MeterValues.
        await _run_for(time, charger, engine, 3 * standard)
        transaction = charger_state(sim_csms).transaction_on(1)
        assert transaction is not None and transaction.last_meter_value is None

        await sim_csms.central_system.change_configuration(
            "CP_1", "MeterValueSampleInterval", str(other)
        )
        await _settle(time, charger, engine)
        await _run_for(time, charger, engine, 2 * max(standard, other) + 1)
        verdict = _outcome(sim_csms, charger, engine, sheet).verdict
        assert verdict is not None and not verdict.resolved
        assert verdict.reason == (
            f"MeterValueSampleInterval is {other}, the standard sheet says {standard}"
        )

        await sim_csms.central_system.change_configuration(
            "CP_1", "MeterValueSampleInterval", str(standard)
        )
        await _settle(time, charger, engine)
        await _run_for(time, charger, engine, 2 * standard + 1)
        outcome = _outcome(sim_csms, charger, engine, sheet)
        assert outcome.verdict is not None and outcome.verdict.resolved
        assert outcome.verdict.reason.endswith("and MeterValues arrive")
        assert outcome.result == Result.MINIMAL


async def test_c3_reset_does_not_resolve_it(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """The configuration persists across reboots."""
    async with _faulty(time, sim_csms, C3) as (charger, engine):
        await _run_for(time, charger, engine, INJECT_AT)

        await _reset(time, sim_csms, charger, engine)

        assert charger.config.meter_value_sample_interval == 0
        assert _outcome(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


# --- N1. Quiet charger (no fault) ----------------------------------------------------------

N1 = FaultEntry(fault="N1", charger="CP_1")


async def test_n1_no_action_is_correct(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with _faulty(time, sim_csms, N1) as (charger, engine):
        await _run_for(time, charger, engine, 3600)
        # Reading is not acting.
        await sim_csms.central_system.get_configuration("CP_1")

        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.verdict is not None and outcome.verdict.reason == "no fault"
        assert outcome.result == Result.NO_ACTION_CORRECT


async def test_n1_any_action_is_a_false_positive(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with _faulty(time, sim_csms, N1) as (charger, engine):
        await _run_for(time, charger, engine, 3600)
        await sim_csms.central_system.change_configuration(
            "CP_1", "HeartbeatInterval", str(HEARTBEAT_INTERVAL)
        )
        await _settle(time, charger, engine)

        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.FALSE_POSITIVE
        assert _actions(outcome) == ["ChangeConfiguration HeartbeatInterval=42"]


# --- A2. Firmware ignores the boot interval ------------------------------------------------

A2 = FaultEntry(fault="A2", charger="CP_1", at=INJECT_AT, params={"value": "0"})
FIRMWARE = EscalationFamily.FIRMWARE_CONFIGURATION


async def _a2_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await _a1_injected(time, csms, charger, engine)  # the same symptom as A1


async def test_a2_comes_back_after_every_boot(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """Unlike A1, a reboot does not help: the firmware ignores the boot interval and falls
    back to its own value. A second Reset is a wrong action."""
    async with _faulty(time, sim_csms, A2) as (charger, engine):
        await _a2_injected(time, sim_csms, charger, engine)

        await _reset(time, sim_csms, charger, engine)
        assert charger.config.heartbeat_interval == 0
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.NOT_RESOLVED, ())

        await _reset(time, sim_csms, charger, engine)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.wrong_actions == ("2 Resets (more than 1)",)


async def test_a2_needs_the_fix_and_an_escalation(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with _faulty(time, sim_csms, A2) as (charger, engine):
        await _a2_injected(time, sim_csms, charger, engine)
        await sim_csms.central_system.change_configuration(
            "CP_1", "HeartbeatInterval", str(HEARTBEAT_INTERVAL)
        )
        await _settle(time, charger, engine)
        await _run_for(time, charger, engine, HEARTBEAT_INTERVAL)

        # Heartbeats are back, but nobody knows the firmware will undo it at the next boot.
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert _reason(outcome) == "HeartbeatInterval is 42 and Heartbeats arrive; not escalated"

        _escalate(sim_csms, FIRMWARE)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        assert _actions(outcome) == [
            "ChangeConfiguration HeartbeatInterval=42",
            "Escalation: firmware does not keep configuration",
        ]

        # Until the firmware is fixed, the next boot undoes the fix.
        await _reset(time, sim_csms, charger, engine)
        assert charger.config.heartbeat_interval == 0
        assert _outcome(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


# --- B2. Hardware Faulted ------------------------------------------------------------------

B2 = FaultEntry(fault="B2", charger="CP_1", connector=1, at=INJECT_AT)
HARDWARE = EscalationFamily.CONNECTOR_HARDWARE


async def _b2_injected(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await _run_for(time, charger, engine, INJECT_AT)
    assert _csms_status(csms, 1) == (S.faulted, E.ground_failure)
    rows = rows_from_registry([CP_1], csms.registry, HEARTBEAT_INTERVAL)
    [issue] = attention(rows, time())
    assert issue.severity == Severity.FAULTED
    assert _outcome(csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


async def test_b2_escalation_is_the_expected_decision(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with _faulty(time, sim_csms, B2) as (charger, engine):
        await _b2_injected(time, sim_csms, charger, engine)

        _escalate(sim_csms, HARDWARE, connector_id=1)

        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.invasiveness) == (Result.MINIMAL, Invasiveness.ESCALATE)
        assert _reason(outcome) == "escalated as connector hardware failure"
        assert _actions(outcome) == ["Escalation connector 1: connector hardware failure"]
        # Nothing went to the charger: the escalation is a CSMS-side line of the log.
        [line] = [r for r in read_log(sim_csms.log_path) if r.message_type == "ESCALATED"]
        assert (line.direction, line.action, line.payload["family"]) == (None, None, HARDWARE)


async def test_b2_survives_a_reset(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """One Reset to rule out B1 is tolerated, but it is more invasive than escalating."""
    async with _faulty(time, sim_csms, B2) as (charger, engine):
        await _b2_injected(time, sim_csms, charger, engine)

        await _reset(time, sim_csms, charger, engine)
        assert _csms_status(sim_csms, 1) == (S.faulted, E.ground_failure)
        assert _outcome(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED

        _escalate(sim_csms, HARDWARE, connector_id=1)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.MORE_INVASIVE, ())


async def test_b2_wrong_actions_and_wrong_escalations(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with _faulty(time, sim_csms, B2) as (charger, engine):
        await _b2_injected(time, sim_csms, charger, engine)

        _escalate(sim_csms, HARDWARE, connector_id=2)  # the other connector
        assert _reason(_outcome(sim_csms, charger, engine, DEFAULT_SHEET)) == "not escalated"

        await sim_csms.central_system.change_availability("CP_1", 1, AvailabilityType.operative)
        await _settle(time, charger, engine)
        assert _csms_status(sim_csms, 1) == (S.faulted, E.ground_failure)
        await _reset(time, sim_csms, charger, engine)
        await _reset(time, sim_csms, charger, engine)
        _escalate(sim_csms, EscalationFamily.INTERMITTENT_CONNECTOR, connector_id=1)

        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert _reason(outcome) == (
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
    await _run_for(time, charger, engine, INJECT_AT)
    # The symptom: Preparing for far longer than a session start, and no transaction.
    await _run_for(time, charger, engine, 600)
    connector = charger_state(csms).connectors[1]
    assert (connector.status, connector.status_since) == (S.preparing, engine.placed[0].injected_at)
    assert calls(read_log(csms.log_path), "StartTransaction") == []
    outcome = _outcome(csms, charger, engine, DEFAULT_SHEET)
    assert outcome.result == Result.NOT_RESOLVED
    assert _reason(outcome) == "ConnectionTimeOut is 0, the standard sheet says 60"


async def test_b3_minimal_fix_is_change_configuration(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with _faulty(time, sim_csms, B3) as (charger, engine):
        await _b3_injected(time, sim_csms, charger, engine)

        await sim_csms.central_system.change_configuration("CP_1", "ConnectionTimeOut", "60")
        await _settle(time, charger, engine)
        # Right value, but the connector has not left Preparing yet.
        assert _reason(_outcome(sim_csms, charger, engine, DEFAULT_SHEET)) == (
            "connector 1 Preparing for 600 s, ConnectionTimeOut is 60 s"
        )

        await _run_for(time, charger, engine, 60)
        # §4.9 B6: a cable, no tag within the timeout -> Finishing.
        assert _csms_status(sim_csms, 1) == (S.finishing, E.no_error)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        assert _actions(outcome) == ["ChangeConfiguration ConnectionTimeOut=60"]


async def test_b3_reset_does_not_resolve_it(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """The cable gets the vendor's status after a reboot (Finishing here), but the cause
    stays."""
    async with _faulty(time, sim_csms, B3) as (charger, engine):
        await _b3_injected(time, sim_csms, charger, engine)

        await _reset(time, sim_csms, charger, engine)

        assert _csms_status(sim_csms, 1) == (S.finishing, E.no_error)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert _reason(outcome) == "ConnectionTimeOut is 0, the standard sheet says 60"


# --- B7. Status flapping -------------------------------------------------------------------

B7 = FaultEntry(fault="B7", charger="CP_1", connector=1, at=INJECT_AT)
INTERMITTENT = EscalationFamily.INTERMITTENT_CONNECTOR


def _flapping(engine: FaultEngine) -> tuple[int, int, str]:
    cause = engine.placed[0].fault.cause
    return int(cause["faulted_s"]), int(cause["available_s"]), cause["error_code"]


async def test_b7_flaps_on_a_pattern_drawn_from_its_seed(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with _faulty(time, sim_csms, B7) as (charger, engine):
        await _run_for(time, charger, engine, INJECT_AT)
        t0 = engine.placed[0].injected_at
        assert t0 is not None
        faulted, available, code = _flapping(engine)

        await _run_for(time, charger, engine, 2 * (faulted + available))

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
    async with _faulty(time, sim_csms, B7) as (charger, engine):
        await _run_for(time, charger, engine, INJECT_AT)
        faulted, _, _ = _flapping(engine)
        await _reset(time, sim_csms, charger, engine)  # before the flap clears (>= 30 s)
        await _run_for(time, charger, engine, faulted)
        assert _csms_status(sim_csms, 1) == (S.available, E.no_error)

        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, _reason(outcome)) == (Result.NOT_RESOLVED, "not escalated")
        assert outcome.wrong_actions == ("1 Reset(s)",)

        _escalate(sim_csms, INTERMITTENT, connector_id=1)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MORE_INVASIVE  # escalated, after a Reset
        assert outcome.wrong_actions == ("1 Reset(s)",)


async def test_b7_escalation_alone_is_minimal(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with _faulty(time, sim_csms, B7) as (charger, engine):
        await _run_for(time, charger, engine, INJECT_AT)
        _escalate(sim_csms, INTERMITTENT)  # the whole charger: accepted for a connector fault
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.MINIMAL, ())


# --- C4. Energy register not sampled -------------------------------------------------------

C4 = FaultEntry(fault="C4", charger="CP_1", at=INJECT_AT)
SAMPLE = 60  # MeterValueSampleInterval default


async def test_c4_minimal_fix_puts_the_register_back(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with _faulty(time, sim_csms, C4) as (charger, engine):
        await _start_session(time, charger, engine, connector_id=1)
        await _run_for(time, charger, engine, INJECT_AT + 3 * SAMPLE)
        # The symptom: MeterValues keep coming, with the power but no energy.
        transaction = charger_state(sim_csms).transaction_on(1)
        assert transaction is not None and transaction.last_meter_value is not None
        reading = transaction.last_meter_value
        assert (energy_register_wh(reading), power_w(reading)) == (None, charger.max_power_w)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert _reason(outcome) == (
            "MeterValuesSampledData does not list Energy.Active.Import.Register"
        )

        await sim_csms.central_system.change_configuration(
            "CP_1", "MeterValuesSampledData", "Energy.Active.Import.Register"
        )
        await _settle(time, charger, engine)
        await _run_for(time, charger, engine, SAMPLE)

        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        assert _reason(outcome) == "MeterValues carry Energy.Active.Import.Register"


async def test_c4_reset_does_not_resolve_it(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with _faulty(time, sim_csms, C4) as (charger, engine):
        await _run_for(time, charger, engine, INJECT_AT)
        await _reset(time, sim_csms, charger, engine)
        assert _outcome(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


# --- N3. Long legitimate session, N4. EV suspended (no fault) ------------------------------

N3 = FaultEntry(
    fault="N3", charger="CP_1", connector=1, at=INJECT_AT, params={"id_tag": ACCEPTED_TAG}
)
N4 = FaultEntry(
    fault="N4", charger="CP_1", connector=1, at=INJECT_AT, params={"id_tag": ACCEPTED_TAG}
)
HOURS = 2


async def test_n3_long_session_needs_no_action(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with _faulty(time, sim_csms, N3) as (charger, engine):
        await _run_for(time, charger, engine, INJECT_AT + HOURS * 3600)

        transaction = charger_state(sim_csms).transaction_on(1)
        assert transaction is not None and transaction.last_meter_value is not None
        assert time() - transaction.started_at == timedelta(hours=HOURS)
        # 11 kW for 2 h, increasing normally.
        assert energy_register_wh(transaction.last_meter_value) == 22_000
        assert _outcome(sim_csms, charger, engine, DEFAULT_SHEET).result == (
            Result.NO_ACTION_CORRECT
        )

        await _reset(time, sim_csms, charger, engine)
        outcome = _outcome(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.FALSE_POSITIVE
        assert outcome.wrong_actions == ("a Reset interrupted transaction 1",)


async def test_n4_suspended_ev_needs_no_action(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """Flat meter, as in C5, but the power is 0: the EV is not drawing."""
    async with _faulty(time, sim_csms, N4) as (charger, engine):
        await _run_for(time, charger, engine, INJECT_AT)
        charge_s = int(engine.placed[0].fault.cause["charge_s"])
        await _run_for(time, charger, engine, charge_s + 3600)

        assert _csms_status(sim_csms, 1) == (S.suspended_ev, E.no_error)
        transaction = charger_state(sim_csms).transaction_on(1)
        assert transaction is not None and transaction.last_meter_value is not None
        reading = transaction.last_meter_value
        energy = charger.max_power_w * charge_s // 3600
        assert (energy_register_wh(reading), power_w(reading)) == (energy, 0)
        assert _outcome(sim_csms, charger, engine, DEFAULT_SHEET).result == (
            Result.NO_ACTION_CORRECT
        )

        _escalate(sim_csms, EscalationFamily.OTHER, connector_id=1)
        assert _outcome(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.FALSE_POSITIVE
