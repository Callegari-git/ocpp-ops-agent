"""Shared steps for the fault tests: one charger "CP_1" against a real CSMS, under virtual
time, with the fault engine. Each step settles (every timer known, nothing in flight) before
time moves, so runs are exact.
"""

import asyncio
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from typing import Any

import pytest
from ocpp.v16.enums import AuthorizationStatus, AvailabilityType, ResetType
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S

from fakes import ACCEPTED_TAG, CALL_TIMEOUT, HEARTBEAT_INTERVAL, CsmsHarness, wait_until
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.commands import CommandTimeoutError
from ocpp_ops.csms.escalation import EscalationFamily
from ocpp_ops.eval.rest import call_at_rest, link_at_rest
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.evaluate import Outcome, evaluate
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.fleet.config import ChargerSpec
from ocpp_ops.fleet.reference import standard_sheet
from ocpp_ops.virtual_time import ManualTime
from session_helpers import boot, charger_state
from sim import (
    REBOOT_DELAY,
    asleep,
    blocked_by_lost_call,
    connection_timers,
    lost_call_timers,
    make_charger,
    read_log,
    running,
)

INJECT_AT = 10  # seconds after the charger's first boot
DEFAULT_SHEET = standard_sheet(2, HEARTBEAT_INTERVAL, {})
CP_1 = ChargerSpec(id="CP_1", vendor="V", model="M", connectors=2, max_power_w=11_000)


def expected_timers(charger: VirtualCharger, engine: FaultEngine) -> int:
    """Timers expected once everything has settled: heartbeat (online) or the reconnect
    delay (offline), meter sampling, ConnectionTimeOut, and faults sleeping (until their
    time, or between two steps). A task whose frame a fault holds (A4) is blocked, not
    asleep."""
    if charger.booted:
        heartbeat_or_reconnect = 1 if charger.config.heartbeat_interval > 0 else 0
    else:
        heartbeat_or_reconnect = 1
    sampling = charger.active_transactions if charger.config.meter_value_sample_interval else 0
    dropped = engine.dropped[charger.id]
    lost = lost_call_timers(charger, dropped) - blocked_by_lost_call(charger, dropped, 0)
    timers = heartbeat_or_reconnect + sampling + connection_timers(charger) + engine.timers
    return timers + lost - engine.holding[charger.id]


async def settle_all(time: ManualTime, charger: VirtualCharger, engine: FaultEngine) -> None:
    await wait_until(
        lambda: (
            # Offline, or behind a lost call, transaction messages wait: no answer comes.
            (
                charger.queued_messages == 0
                or not charger.booted
                or lost_call_timers(charger, engine.dropped[charger.id])
            )
            and link_at_rest(charger)
            # The in-flight rule of fault runs: a call may wait for an answer a fault
            # dropped (its timer is in expected_timers), never for one on its way.
            and call_at_rest(charger, engine.dropped[charger.id], engine.holding[charger.id])
            and engine.injecting == 0
            and asleep(time, expected_timers(charger, engine), answer_timer_expected=True)
        )
    )


async def run_for(
    time: ManualTime, charger: VirtualCharger, engine: FaultEngine, seconds: float
) -> None:
    """Let `seconds` of virtual time pass, one timer at a time."""
    until = time() + timedelta(seconds=seconds)
    while (deadline := time.next_deadline) is not None and deadline <= until:
        time.advance_to_next()
        await settle_all(time, charger, engine)
    time.current = until  # nothing is due before it: safe to jump


@asynccontextmanager
async def faulty(
    time: ManualTime,
    csms: CsmsHarness,
    *entries: FaultEntry,
    initial_config: dict[str, str] | None = None,
) -> AsyncIterator[tuple[VirtualCharger, FaultEngine]]:
    """A booted charger with the fault engine started (faults due at their `at`)."""
    engine = FaultEngine(
        entries,
        seed=0,
        now=time,
        sleep=time.sleep,
        maintenance=csms.central_system.maintenance,
        registrations=csms.central_system.registrations,
    )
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


def outcome_of(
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


async def reset_via_csms(
    time: ManualTime,
    csms: CsmsHarness,
    charger: VirtualCharger,
    engine: FaultEngine,
    reset_type: ResetType = ResetType.soft,
) -> None:
    """Reset through the CSMS, then the reboot, the boot and its statuses."""
    result = await csms.central_system.reset("CP_1", reset_type)
    assert result.status.value == "Accepted"
    await wait_until(lambda: not charger.connected and asleep(time, 1 + engine.timers, charger))
    assert time.advance_to_next() == REBOOT_DELAY
    await wait_until(lambda: charger.booted)
    await settle_all(time, charger, engine)


async def start_charging(
    time: ManualTime, charger: VirtualCharger, engine: FaultEngine, connector_id: int
) -> None:
    await charger.plug_in(connector_id)
    assert await charger.authorize(connector_id, ACCEPTED_TAG) == AuthorizationStatus.accepted
    await charger.start(connector_id)
    await settle_all(time, charger, engine)


async def make_operative(
    time: ManualTime, csms: CsmsHarness, charger: VirtualCharger, engine: FaultEngine
) -> None:
    """ChangeAvailability Operative on connector 1. The charger changes the status after
    answering, in a session task: wait for its StatusNotification, then for the timers."""
    await csms.central_system.change_availability("CP_1", 1, AvailabilityType.operative)
    await wait_until(lambda: csms_status(csms, 1)[0] == S.available)
    await settle_all(time, charger, engine)


def csms_status(csms: CsmsHarness, connector_id: int) -> tuple[S | None, E | None]:
    connector = charger_state(csms).connectors[connector_id]
    return connector.status, connector.error_code


def action_names(outcome: Outcome) -> list[str]:
    return [action.description for action in outcome.actions]


def escalate(csms: CsmsHarness, family: EscalationFamily, connector_id: int | None = None) -> None:
    csms.central_system.escalate("CP_1", family, "seen from the CSMS: see the log", connector_id)


def reason_of(outcome: Outcome) -> str:
    assert outcome.verdict is not None
    return outcome.verdict.reason


async def command_times_out(time: ManualTime, command: Coroutine[Any, Any, Any]) -> None:
    """Send a CSMS command the charger will never answer. Its answer timeout runs on
    virtual time (timed_calls.py): wait until it sleeps, move time by exactly that much,
    and the command fails with CommandTimeoutError."""
    sleepers = time.sleeper_count
    task = asyncio.create_task(command)
    # One more sleep: the command's answer timer (the CSMS's own), counted on purpose.
    await wait_until(lambda: asleep(time, sleepers + 1, answer_timer_expected=True))
    assert time.advance_to_next() == CALL_TIMEOUT
    with pytest.raises(CommandTimeoutError):
        await task
