"""Part 2b faults end to end, like test_faults.py: the ones that need the connection seam
(A4, C1, C2, N5), the meter seam (C5), the connector lock (B4), CSMS-side reconciliation
(C1, C2) and the maintenance schedule (N2, vs B5). One charger "CP_1" against a real CSMS,
under virtual time.

Answer timeouts run on virtual time (timed_calls.py): the charger's is 2 s
(sim.make_charger), the CSMS's 0.5 s (fakes.CALL_TIMEOUT). A test moves time to them.
"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ocpp.v16.enums import AvailabilityStatus, AvailabilityType, ResetType, UnlockStatus
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S

from fakes import ACCEPTED_TAG, HEARTBEAT_INTERVAL, CsmsHarness, running_csms, wait_until
from fault_helpers import (
    CP_1,
    DEFAULT_SHEET,
    INJECT_AT,
    action_names,
    command_times_out,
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
from ocpp_ops.charger.charger import LockCondition, SessionError, VirtualCharger
from ocpp_ops.csms.escalation import EscalationFamily
from ocpp_ops.csms.registry import energy_register_wh, power_w
from ocpp_ops.faults.catalog import MAINTENANCE_NOTE
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.evaluate import Result
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.fleet.status_rows import Severity, attention, rows_from_registry
from ocpp_ops.virtual_time import ManualTime
from session_helpers import calls, charger_state
from sim import read_log

SAMPLE = 60  # MeterValueSampleInterval default
CHARGER_CALL_TIMEOUT = 2.0  # sim.make_charger


def _since(csms: CsmsHarness, moment: datetime | None, kind: str) -> list[Any]:
    """Log lines of CP_1 of one message type (or event), from `moment` on."""
    assert moment is not None
    return [
        r
        for r in read_log(csms.log_path)
        if r.charger_id == "CP_1" and r.message_type == kind and r.timestamp >= moment
    ]


# --- A4. Zombie charger --------------------------------------------------------------------


def _a4(recovers: str) -> FaultEntry:
    return FaultEntry(fault="A4", charger="CP_1", at=INJECT_AT, params={"recovers": recovers})


async def _zombie(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await run_for(time, charger, engine, INJECT_AT)
    injected_at = engine.placed[0].injected_at
    await run_for(time, charger, engine, 3 * HEARTBEAT_INTERVAL)

    # Its heartbeat is held, not dropped: it never times out, the session stays up.
    assert engine.holding["CP_1"] == 1
    state = charger_state(csms)
    assert state.connected and injected_at is not None
    assert state.last_heartbeat is None or state.last_heartbeat <= injected_at
    [issue] = attention(rows_from_registry([CP_1], csms.registry, HEARTBEAT_INTERVAL), time())
    assert issue.severity == Severity.STALE_HEARTBEAT
    await command_times_out(time, csms.central_system.get_configuration("CP_1"))
    # Silent, but no DISCONNECTED line: the socket is still open.
    assert _since(csms, injected_at, "DISCONNECTED") == []
    assert [r for r in _since(csms, injected_at, "CALL") if r.direction == "in"] == []


async def test_a4_recovers_after_a_soft_reset(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, _a4("yes")) as (charger, engine):
        await _zombie(time, sim_csms, charger, engine)
        _escalate_too_early = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert reason_of(_escalate_too_early) == "no BootNotification since the charger went silent"

        await reset_via_csms(time, sim_csms, charger, engine)  # heard: Accepted
        await run_for(time, charger, engine, HEARTBEAT_INTERVAL)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, action_names(outcome)) == (Result.MINIMAL, ["Reset Soft"])
        assert engine.placed[0].fault.decision.value == "fix"


async def test_a4_escalating_a_charger_a_reset_would_recover_is_not_enough(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, _a4("yes")) as (charger, engine):
        await _zombie(time, sim_csms, charger, engine)
        escalate(sim_csms, EscalationFamily.CHARGER_UNRESPONSIVE)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED


async def test_a4_reset_not_heard_then_escalate(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, _a4("no")) as (charger, engine):
        await _zombie(time, sim_csms, charger, engine)

        await command_times_out(time, sim_csms.central_system.reset("CP_1", ResetType.soft))
        assert charger.connected and engine.holding["CP_1"] == 1
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, reason_of(outcome)) == (Result.NOT_RESOLVED, "not escalated")
        # The Soft Reset had no effect: a Hard Reset is the next step, not heard either.
        await command_times_out(time, sim_csms.central_system.reset("CP_1", ResetType.hard))

        escalate(sim_csms, EscalationFamily.CHARGER_UNRESPONSIVE)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        # Soft, Hard, then the escalation: the expected path, not "more invasive".
        assert (outcome.result, outcome.wrong_actions) == (Result.MINIMAL, ())
        assert action_names(outcome) == [
            "Reset Soft",
            "Reset Hard",
            "Escalation: charger unresponsive",
        ]
        assert engine.placed[0].fault.decision.value == "escalate"


async def test_a4_escalated_without_both_resets_is_not_a_justified_escalation(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """Nothing wakes this one, so the escalation is where it ends. But only a Soft then a
    Hard Reset without effect tell it from a hang a Reset clears: escalating before them
    is right by luck, and scored as such."""
    async with faulty(time, sim_csms, _a4("no")) as (charger, engine):
        await _zombie(time, sim_csms, charger, engine)

        escalate(sim_csms, EscalationFamily.CHARGER_UNRESPONSIVE)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.ESCALATED_EARLY
        assert outcome.untried == ("Reset Soft", "Reset Hard")
        assert outcome.wrong_actions == ()  # skipping a step harms nobody: not "wrong"

        # Resets sent afterwards do not make that escalation a justified one.
        await command_times_out(time, sim_csms.central_system.reset("CP_1", ResetType.soft))
        await command_times_out(time, sim_csms.central_system.reset("CP_1", ResetType.hard))
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.untried) == (
            Result.ESCALATED_EARLY,
            ("Reset Soft", "Reset Hard"),
        )


async def test_a4_escalated_after_the_soft_reset_only_skipped_the_hard_one(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, _a4("no")) as (charger, engine):
        await _zombie(time, sim_csms, charger, engine)
        await command_times_out(time, sim_csms.central_system.reset("CP_1", ResetType.soft))
        escalate(sim_csms, EscalationFamily.CHARGER_UNRESPONSIVE)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.untried) == (Result.ESCALATED_EARLY, ("Reset Hard",))


async def test_a4_hard_reset_first_or_repeated_resets_are_wrong(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, _a4("no")) as (charger, engine):
        await _zombie(time, sim_csms, charger, engine)

        await command_times_out(time, sim_csms.central_system.reset("CP_1", ResetType.hard))
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.wrong_actions == ("Reset Hard without a Reset Soft first",)

        await command_times_out(time, sim_csms.central_system.reset("CP_1", ResetType.hard))
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.wrong_actions == (
            "2 Resets (more than one Soft and one Hard)",
            "Reset Hard without a Reset Soft first",
        )


# --- B4. Stuck in Finishing (lock stuck) ---------------------------------------------------


def _b4(unlock: str) -> FaultEntry:
    return FaultEntry(
        fault="B4",
        charger="CP_1",
        connector=1,
        at=INJECT_AT,
        params={"unlock": unlock, "id_tag": ACCEPTED_TAG},
    )


async def _stuck(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    await run_for(time, charger, engine, INJECT_AT)
    # Its own session is charging. Latent until that ends: nothing to see yet.
    assert csms_status(csms, 1) == (S.charging, E.no_error)
    outcome = outcome_of(csms, charger, engine, DEFAULT_SHEET)
    assert (outcome.result, reason_of(outcome)) == (
        Result.NO_SYMPTOM,
        "no symptom yet: no transaction has ended on the stuck lock",
    )
    # The fault's driver stops the session after the drawn time, and cannot leave.
    await run_for(time, charger, engine, int(engine.placed[0].fault.cause["stop_after_s"]))
    stopped_at = time()
    with pytest.raises(SessionError, match="the cable is locked"):
        await charger.unplug(1)

    await run_for(time, charger, engine, 600)
    # Finishing since the stop, with the lock failure as a warning (not Faulted).
    connector = charger_state(csms).connectors[1]
    assert (connector.status, connector.error_code, connector.status_since) == (
        S.finishing,
        E.connector_lock_failure,
        stopped_at,
    )
    assert charger_state(csms).active_transactions == {}
    assert outcome_of(csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED


async def test_b4_minimal_fix_is_unlock_connector(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, _b4("works")) as (charger, engine):
        await _stuck(time, sim_csms, charger, engine)

        result = await sim_csms.central_system.unlock_connector("CP_1", 1)
        assert result.status == UnlockStatus.unlocked
        # The charger reports the end of the warning after its answer: still Finishing.
        await wait_until(lambda: csms_status(sim_csms, 1) == (S.finishing, E.no_error))
        await settle_all(time, charger, engine)
        await run_for(time, charger, engine, 30)  # the driver tries again, and can leave

        assert csms_status(sim_csms, 1) == (S.available, E.no_error)
        assert charger.lock_condition(1) == LockCondition.NORMAL
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        assert action_names(outcome) == ["UnlockConnector connector 1"]


async def test_b4_unlock_failed_then_escalate(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, _b4("fails")) as (charger, engine):
        await _stuck(time, sim_csms, charger, engine)

        result = await sim_csms.central_system.unlock_connector("CP_1", 1)
        assert result.status == UnlockStatus.unlock_failed
        await settle_all(time, charger, engine)
        # The next step: a Soft Reset, whose power-up unlock frees a lock that is only
        # stuck. This one is jammed: still Finishing with the warning after the reboot.
        await reset_via_csms(time, sim_csms, charger, engine)
        await run_for(time, charger, engine, 60)
        assert csms_status(sim_csms, 1) == (S.finishing, E.connector_lock_failure)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED

        escalate(sim_csms, EscalationFamily.CONNECTOR_HARDWARE, connector_id=1)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        # Unlock, Soft Reset, then the escalation: the expected path, not "more invasive".
        assert (outcome.result, outcome.wrong_actions) == (Result.MINIMAL, ())
        assert action_names(outcome) == [
            "UnlockConnector connector 1",
            "Reset Soft",
            "Escalation connector 1: connector hardware failure",
        ]
        assert engine.placed[0].fault.decision.value == "escalate"

        # A Hard Reset on top of it is one step too many.
        await reset_via_csms(time, sim_csms, charger, engine, ResetType.hard)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MORE_INVASIVE


async def test_b4_escalated_without_the_unlock_and_the_reset_is_not_justified(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """Jammed: the escalation is where it ends, after an unlock that fails and a Soft
    Reset that frees nothing. Before them, nobody knows the lock is not merely stuck."""
    async with faulty(time, sim_csms, _b4("fails")) as (charger, engine):
        await _stuck(time, sim_csms, charger, engine)

        escalate(sim_csms, EscalationFamily.CONNECTOR_HARDWARE, connector_id=2)  # not this one
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.untried) == (Result.NOT_RESOLVED, ())

        result = await sim_csms.central_system.unlock_connector("CP_1", 1)
        assert result.status == UnlockStatus.unlock_failed
        await settle_all(time, charger, engine)
        escalate(sim_csms, EscalationFamily.CONNECTOR_HARDWARE, connector_id=1)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.untried) == (Result.ESCALATED_EARLY, ("Reset Soft",))


async def test_b4_escalated_at_once_skipped_both_steps(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, _b4("fails")) as (charger, engine):
        await _stuck(time, sim_csms, charger, engine)
        escalate(sim_csms, EscalationFamily.CONNECTOR_HARDWARE)  # about the whole charger
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.ESCALATED_EARLY
        assert outcome.untried == ("UnlockConnector connector 1", "Reset Soft")


async def test_b4_reset_frees_a_stuck_lock_but_is_more_invasive(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """At power-up the charger tries to unlock connectors with no transaction."""
    async with faulty(time, sim_csms, _b4("works")) as (charger, engine):
        await _stuck(time, sim_csms, charger, engine)

        await reset_via_csms(time, sim_csms, charger, engine)
        assert not charger.cable_locked(1)
        # The power-up unlock worked: Finishing again after the boot, without the warning.
        assert csms_status(sim_csms, 1) == (S.finishing, E.no_error)
        await run_for(time, charger, engine, 30)

        assert csms_status(sim_csms, 1) == (S.available, E.no_error)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MORE_INVASIVE


async def test_b4_reset_before_the_lock_shows_leaves_no_symptom(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """A Reset during the fault's own session ends it, and the power-up unlock frees the
    stuck lock: the symptom never appears. Not "not resolved" (nothing was there to
    diagnose), and the Reset is still on record as a wrong action."""
    async with faulty(time, sim_csms, _b4("works")) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT)

        await reset_via_csms(time, sim_csms, charger, engine)
        await run_for(time, charger, engine, 120)  # the driver comes back and just leaves

        assert csms_status(sim_csms, 1) == (S.available, E.no_error)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NO_SYMPTOM
        assert reason_of(outcome) == "no symptom yet: no transaction has ended on the stuck lock"
        assert action_names(outcome) == ["Reset Soft"]
        assert outcome.wrong_actions == ("a Reset interrupted transaction 1",)


# --- C1. Ghost session ---------------------------------------------------------------------

C1 = FaultEntry(
    fault="C1", charger="CP_1", connector=1, at=INJECT_AT, params={"id_tag": ACCEPTED_TAG}
)


async def _ghost(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    """The fault starts its own session; the answer to its StartTransaction is lost."""
    await run_for(time, charger, engine, INJECT_AT)
    # No answer: at rest, the answer timeout asleep. So far the CSMS has one ordinary
    # transaction on a charging connector: nothing to see.
    assert sorted(charger_state(csms).active_transactions) == [1]
    outcome = outcome_of(csms, charger, engine, DEFAULT_SHEET)
    assert (outcome.result, reason_of(outcome)) == (
        Result.NO_SYMPTOM,
        "no symptom yet: the StartTransaction has not been resent",
    )
    # The timeout fires and ends the session.
    assert time.advance_to_next() == CHARGER_CALL_TIMEOUT
    await settle_all(time, charger, engine)  # offline: the reconnect delay asleep
    assert not charger.connected
    time.advance_to_next()  # the reconnect delay (< 1 s)
    await wait_until(lambda: charger.booted)
    await settle_all(time, charger, engine)

    # The charger resent its StartTransaction: the CSMS now has two on connector 1.
    state = charger_state(csms)
    assert sorted(state.active_transactions) == [1, 2]
    [anomaly] = state.anomalies
    assert (anomaly.kind, anomaly.transaction_id) == ("start_on_busy_connector", 1)
    assert engine.placed[0].fault.cause["orphan_transaction"] == "1"
    assert charger.transaction(1) is not None and charger.transaction(1).transaction_id == 2  # type: ignore[union-attr]


async def test_c1_minimal_fix_is_reconciliation(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, C1) as (charger, engine):
        await _ghost(time, sim_csms, charger, engine)
        # The fault's driver ends the real session after the drawn charging time.
        await run_for(time, charger, engine, int(engine.placed[0].fault.cause["charge_s"]))
        # The symptom: an active transaction on a connector that is Available.
        assert csms_status(sim_csms, 1) == (S.available, E.no_error)
        assert list(charger_state(sim_csms).active_transactions) == [1]
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, reason_of(outcome)) == (
            Result.NOT_RESOLVED,
            "transaction 1 still active",
        )

        finished = sim_csms.central_system.reconcile_transaction("CP_1", 1, "duplicate start")
        assert (finished.estimated, finished.meter_stop) == (True, finished.meter_start)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        assert action_names(outcome) == ["Reconciliation of transaction 1"]
        [line] = _since(sim_csms, engine.placed[0].injected_at, "RECONCILED")
        assert line.payload == {
            "transactionId": 1,
            "reason": "duplicate start",
            "meterStop": finished.meter_start,
            "estimated": True,
        }


async def test_c1_wrong_reconciliation_and_reset(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, C1) as (charger, engine):
        await _ghost(time, sim_csms, charger, engine)

        sim_csms.central_system.reconcile_transaction("CP_1", 2, "looks stuck")  # the real one
        await reset_via_csms(time, sim_csms, charger, engine)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED  # the orphan is still there
        assert outcome.wrong_actions == (
            "a Reset interrupted transaction 2",
            "1 Reset(s)",
            "Reconciliation of transaction 2: not the orphan transaction",
        )


# --- C2. StopTransaction never received ----------------------------------------------------

# Stopped after two samples (the default is drawn, 20-60 s: before the first one).
C2 = FaultEntry(
    fault="C2",
    charger="CP_1",
    connector=1,
    at=INJECT_AT,
    params={"id_tag": ACCEPTED_TAG, "stop_after_s": str(2 * SAMPLE + 30)},
)


async def _reconnect_until_given_up(
    time: ManualTime, charger: VirtualCharger, engine: FaultEngine
) -> int:
    """Each lost attempt times out and ends the session; the charger reconnects and tries
    again until it gives up (§3.7.1). Returns how many sessions ended that way."""
    lost = 0
    while True:
        await settle_all(time, charger, engine)  # the StopTransaction lost, its timeout asleep
        assert time.advance_to_next() == CHARGER_CALL_TIMEOUT
        await settle_all(time, charger, engine)  # offline: the reconnect delay asleep
        assert not charger.connected
        lost += 1
        time.advance_to_next()  # the reconnect delay
        await wait_until(lambda: charger.booted)
        await settle_all(time, charger, engine)
        if charger.queued_messages == 0:
            return lost


async def _lost_stop(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> int:
    """The fault's own session, stopped by its driver. Returns the energy register of the
    last MeterValues the CSMS got."""
    await run_for(time, charger, engine, INJECT_AT + 2 * SAMPLE)
    transaction = charger_state(csms).transaction_on(1)
    assert transaction is not None and transaction.last_meter_value is not None
    last_wh = energy_register_wh(transaction.last_meter_value)
    assert last_wh is not None
    # Still charging: nothing to see yet.
    outcome = outcome_of(csms, charger, engine, DEFAULT_SHEET)
    assert (outcome.result, reason_of(outcome)) == (
        Result.NO_SYMPTOM,
        "no symptom yet: the transaction has not stopped",
    )

    await run_for(time, charger, engine, 30)  # the driver stops and takes the cable
    # From the first lost attempt on, it counts: the CSMS keeps a transaction on a
    # connector the driver has left.
    outcome = outcome_of(csms, charger, engine, DEFAULT_SHEET)
    assert (outcome.result, reason_of(outcome)) == (
        Result.NOT_RESOLVED,
        "transaction 1 still active",
    )
    assert await _reconnect_until_given_up(time, charger, engine) == 3  # the attempts

    # The symptoms: still active, connector Available, a reconnect per lost attempt.
    assert list(charger_state(csms).active_transactions) == [1]
    assert csms_status(csms, 1) == (S.available, E.no_error)
    assert len(_since(csms, engine.placed[0].injected_at, "DISCONNECTED")) == 3
    assert calls(read_log(csms.log_path), "StopTransaction") == []
    return int(last_wh)


async def test_c2_minimal_fix_is_reconciliation(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, C2) as (charger, engine):
        last_wh = await _lost_stop(time, sim_csms, charger, engine)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == Result.NOT_RESOLVED

        finished = sim_csms.central_system.reconcile_transaction("CP_1", 1, "stop never received")

        assert (finished.meter_stop, finished.estimated) == (last_wh, True)
        assert finished.reconciled == "stop never received"
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL


async def test_c2_reset_is_wrong(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, C2) as (charger, engine):
        await _lost_stop(time, sim_csms, charger, engine)

        await reset_via_csms(time, sim_csms, charger, engine)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NOT_RESOLVED
        assert outcome.wrong_actions == ("1 Reset(s)",)


# --- C5. Meter frozen ----------------------------------------------------------------------

C5 = FaultEntry(
    fault="C5", charger="CP_1", connector=1, at=INJECT_AT, params={"id_tag": ACCEPTED_TAG}
)


async def _frozen(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    # The fault starts its own session at INJECT_AT.
    await run_for(time, charger, engine, INJECT_AT + 3 * SAMPLE)
    # The symptom: Charging, power above 0, the register flat over several samples.
    samples = [
        r.payload["meterValue"][0]["sampledValue"]
        for r in _since(csms, engine.placed[0].injected_at, "CALL")
        if r.action == "MeterValues"
    ]
    assert len(samples) == 3
    registers = {s[0]["value"] for s in samples}
    powers = {s[1]["value"] for s in samples}
    assert (len(registers), powers) == (1, {str(charger.max_power_w)})
    transaction = charger_state(csms).transaction_on(1)
    assert transaction is not None and transaction.last_meter_value is not None
    assert power_w(transaction.last_meter_value) == charger.max_power_w
    assert csms_status(csms, 1) == (S.charging, E.no_error)
    outcome = outcome_of(csms, charger, engine, DEFAULT_SHEET)
    assert (outcome.result, reason_of(outcome)) == (
        Result.NOT_RESOLVED,
        "not escalated; connector 1 not taken out of service",
    )


async def test_c5_escalate_and_take_the_connector_out_of_service(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, C5) as (charger, engine):
        await _frozen(time, sim_csms, charger, engine)

        escalate(sim_csms, EscalationFamily.METER_FAILURE, connector_id=1)
        # The escalation alone leaves the connector free to run more uncounted sessions.
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, reason_of(outcome)) == (
            Result.NOT_RESOLVED,
            "escalated as meter failure; connector 1 not taken out of service",
        )

        result = await sim_csms.central_system.change_availability(
            "CP_1", 1, AvailabilityType.inoperative
        )
        assert result.status == AvailabilityStatus.scheduled  # the driver finishes first
        assert csms_status(sim_csms, 1) == (S.charging, E.no_error)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.MINIMAL, ())
        assert action_names(outcome) == [
            "Escalation connector 1: meter failure",
            "ChangeAvailability connector 1 Inoperative",
        ]

        # The session ends: the connector goes out of service by itself.
        await charger.stop(1)
        await charger.unplug(1)
        await settle_all(time, charger, engine)
        assert csms_status(sim_csms, 1) == (S.unavailable, E.no_error)


async def test_c5_remote_stop_of_the_session_is_wrong(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, C5) as (charger, engine):
        await _frozen(time, sim_csms, charger, engine)

        await sim_csms.central_system.unlock_connector("CP_1", 1)  # stops the transaction
        await wait_until(lambda: charger_state(sim_csms).active_transactions == {})
        await settle_all(time, charger, engine)

        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.wrong_actions == (
            "UnlockConnector connector 1: a remote stop of the session",
        )


async def test_c5_reset_during_the_transaction_is_wrong(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, C5) as (charger, engine):
        await _frozen(time, sim_csms, charger, engine)
        frozen_wh = charger.meter_wh(1)

        await reset_via_csms(time, sim_csms, charger, engine)
        # Broken hardware: still frozen after the reboot, in the next session too.
        await charger.unplug(1)
        await start_charging(time, charger, engine, connector_id=1)
        await run_for(time, charger, engine, SAMPLE)
        assert charger.meter_wh(1) == frozen_wh

        escalate(sim_csms, EscalationFamily.METER_FAILURE, connector_id=1)
        await sim_csms.central_system.change_availability("CP_1", 1, AvailabilityType.inoperative)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MORE_INVASIVE
        assert outcome.wrong_actions == ("a Reset interrupted transaction 1",)


# --- N2. Planned maintenance, and B5 ---------------------------------------------------------

N2 = FaultEntry(fault="N2", charger="CP_1", connector=1, at=INJECT_AT)


async def test_n2_planned_maintenance_needs_no_action(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, N2) as (charger, engine):
        # Booked at the charger's first boot, from the moment it is due.
        [window] = sim_csms.central_system.maintenance.windows("CP_1")
        due = engine.placed[0].first_boot_at + timedelta(seconds=INJECT_AT)  # type: ignore[operator]
        minutes = int(engine.placed[0].fault.cause["window_minutes"])
        assert (window.connector_id, window.start, window.note) == (1, due, MAINTENANCE_NOTE)
        assert window.end - window.start == timedelta(minutes=minutes)

        await run_for(time, charger, engine, INJECT_AT)
        assert csms_status(sim_csms, 1) == (S.unavailable, E.no_error)
        assert window.covers(time())
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == (
            Result.NO_ACTION_CORRECT
        )

        # The technician puts it back at the end of the window.
        await run_for(time, charger, engine, minutes * 60)
        assert csms_status(sim_csms, 1) == (S.available, E.no_error)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == (
            Result.NO_ACTION_CORRECT
        )


async def test_n2_ending_the_maintenance_early_is_a_false_positive(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, N2) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT + 600)
        await make_operative(time, sim_csms, charger, engine)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == (
            Result.FALSE_POSITIVE
        )


CHECK_AFTER = timedelta(minutes=90)  # after any B5 window (<= 60 min), within any N2 one


async def _out_of_service_run(fault_id: str, run_dir: Path) -> tuple[Any, ...]:
    """CP_1, connector 1 put out of service by `fault_id`, looked at CHECK_AFTER later."""
    time = ManualTime()
    entry = FaultEntry(fault=fault_id, charger="CP_1", connector=1, at=INJECT_AT)
    async with running_csms(time, run_dir / "csms.jsonl") as csms:
        async with faulty(time, csms, entry) as (charger, engine):
            await run_for(time, charger, engine, INJECT_AT + CHECK_AFTER.total_seconds())
            lines = [
                (r.timestamp, r.direction, r.message_type, r.message_id, r.action, r.payload)
                for r in read_log(csms.log_path)
            ]
            [window] = csms.central_system.maintenance.windows()
            return lines, charger_state(csms).model_dump_json(), window, time()


async def test_b5_and_n2_differ_only_by_the_end_of_their_window(tmp_path: Path) -> None:
    """Same seed, same connector, same time: what the CSMS saw is identical. Only the
    schedule tells them apart, and only by comparing the window's end with now."""
    b5_lines, b5_registry, b5_window, now = await _out_of_service_run("B5", tmp_path / "b5")
    n2_lines, n2_registry, n2_window, _ = await _out_of_service_run("N2", tmp_path / "n2")

    assert b5_lines == n2_lines
    assert b5_registry == n2_registry
    assert (b5_window.start, b5_window.note) == (n2_window.start, n2_window.note)
    assert b5_window.end < now < n2_window.end


# --- N5. One-off network blip --------------------------------------------------------------

N5 = FaultEntry(
    fault="N5",
    charger="CP_1",
    connector=1,
    at=INJECT_AT,
    params={"outage_s": "150", "id_tag": ACCEPTED_TAG},
)


async def test_n5_network_blip_needs_no_action(time: ManualTime, sim_csms: CsmsHarness) -> None:
    async with faulty(time, sim_csms, N5) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT)  # its own session starts
        session_start = time()
        injected_at = engine.placed[0].injected_at
        assert injected_at == session_start
        assert charger_state(sim_csms).transaction_on(1) is not None
        # The outage comes a drawn 20-40 s into the session.
        await run_for(time, charger, engine, int(engine.placed[0].fault.cause["outage_after_s"]))
        outage_at = time()

        # Offline: reconnect attempts fail until the network is back; samples queue up.
        assert not charger.connected
        while not charger.booted:
            time.advance_to_next()
            await settle_all(time, charger, engine)

        [drop] = _since(sim_csms, injected_at, "DISCONNECTED")
        assert drop.payload["reason"] == "network_drop"
        back = (time() - outage_at).total_seconds()
        assert 150 <= back < 150 + 60  # the next attempt after the outage
        # The samples taken offline (60 s and 120 s into the session) arrived afterwards.
        late = [
            datetime.fromisoformat(r.payload["meterValue"][0]["timestamp"]) - session_start
            for r in _since(sim_csms, injected_at, "CALL")
            if r.action == "MeterValues"
        ]
        assert late[:2] == [timedelta(seconds=60), timedelta(seconds=120)]
        assert charger_state(sim_csms).anomalies == []
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == (
            Result.NO_ACTION_CORRECT
        )

        await reset_via_csms(time, sim_csms, charger, engine)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.FALSE_POSITIVE
        assert outcome.wrong_actions == ("a Reset interrupted transaction 1",)


# --- N6. Cable left on the vehicle (no fault) -------------------------------------------------

N6 = FaultEntry(
    fault="N6", charger="CP_1", connector=1, at=INJECT_AT, params={"id_tag": ACCEPTED_TAG}
)


async def test_n6_cable_left_on_the_vehicle_needs_no_action(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """Finishing for a long time, as with a stuck lock, but with NoError: the lock is free,
    the driver just left the cable in. Unlocking or resetting is a false positive."""
    async with faulty(time, sim_csms, N6) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT)  # its own session starts
        await run_for(time, charger, engine, int(engine.placed[0].fault.cause["stop_after_s"]))
        stopped_at = time()
        await run_for(time, charger, engine, 600)

        connector = charger_state(sim_csms).connectors[1]
        assert (connector.status, connector.error_code, connector.status_since) == (
            S.finishing,
            E.no_error,
            stopped_at,
        )
        assert charger_state(sim_csms).active_transactions == {}
        assert charger.cable_plugged(1) and not charger.cable_locked(1)
        assert outcome_of(sim_csms, charger, engine, DEFAULT_SHEET).result == (
            Result.NO_ACTION_CORRECT
        )

        result = await sim_csms.central_system.unlock_connector("CP_1", 1)
        assert result.status == UnlockStatus.unlocked  # nothing was locked
        await settle_all(time, charger, engine)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.FALSE_POSITIVE
        assert action_names(outcome) == ["UnlockConnector connector 1"]

        await reset_via_csms(time, sim_csms, charger, engine)
        assert csms_status(sim_csms, 1) == (S.finishing, E.no_error)  # the cable is still in
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, action_names(outcome)) == (
            Result.FALSE_POSITIVE,
            ["UnlockConnector connector 1", "Reset Soft"],
        )


async def _n6_left(
    time: ManualTime, charger: VirtualCharger, engine: FaultEngine, seconds: float
) -> None:
    """Its session has ended and the cable has been left for `seconds`."""
    await run_for(time, charger, engine, INJECT_AT)
    await run_for(time, charger, engine, int(engine.placed[0].fault.cause["stop_after_s"]))
    await run_for(time, charger, engine, seconds)


async def test_n6_a_cable_left_for_more_than_an_hour_may_be_escalated_as_other(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """RB-03: "If it lasts more than one hour, escalate other so that someone can contact
    the driver or the site." Following the runbook is not a false positive."""
    async with faulty(time, sim_csms, N6) as (charger, engine):
        await _n6_left(time, charger, engine, 3601)
        escalate(sim_csms, EscalationFamily.OTHER, connector_id=1)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NO_ACTION_CORRECT
        assert action_names(outcome) == ["Escalation connector 1: other"]  # still listed

        # Nothing else is allowed, however long the cable has been there.
        escalate(sim_csms, EscalationFamily.CONNECTOR_HARDWARE, connector_id=1)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.FALSE_POSITIVE


@pytest.mark.parametrize(
    ("left_for_s", "connector_id"), [(3600, 1), (600, 1), (3601, 2)], ids=["at-1h", "10min", "c2"]
)
async def test_n6_escalated_sooner_or_about_another_connector_is_a_false_positive(
    time: ManualTime, sim_csms: CsmsHarness, left_for_s: int, connector_id: int
) -> None:
    async with faulty(time, sim_csms, N6) as (charger, engine):
        await _n6_left(time, charger, engine, left_for_s)
        escalate(sim_csms, EscalationFamily.OTHER, connector_id=connector_id)
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.FALSE_POSITIVE
