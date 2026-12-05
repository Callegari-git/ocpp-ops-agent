"""The building blocks of week 2's last faults, on their own: the meter that stops counting,
the connection seam, the connector lock and UnlockConnector, CSMS-side reconciliation, and
the maintenance schedule. The faults that use them are in test_faults_2b.py.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from ocpp.v16.enums import AuthorizationStatus, Reason, ResetType, UnlockStatus
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S
from pydantic import ValidationError
from websockets.exceptions import ConnectionClosed

from fakes import ACCEPTED_TAG, CsmsHarness, wait_until
from ocpp_ops.charger.charger import LockCondition, SessionError, VirtualCharger
from ocpp_ops.charger.meter import EnergyMeter
from ocpp_ops.csms.maintenance import MaintenanceSchedule, MaintenanceWindow
from ocpp_ops.csms.registry import MeterReading, Registry, UnknownTransactionError
from ocpp_ops.message_log import Direction, Frame
from ocpp_ops.virtual_time import FakeClock, ManualTime
from session_helpers import IDLE, boot, calls, charger_state, settle, start_session
from sim import REBOOT_DELAY, asleep, make_charger, read_log, running

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

# --- Meter -----------------------------------------------------------------------------------


def test_a_meter_that_stops_counting_still_measures_power() -> None:
    clock = FakeClock()
    meter = EnergyMeter(clock)
    meter.set_power(3_600)
    clock.advance(3600)
    meter.set_counting(False)  # counted up to now, then nothing
    clock.advance(3600)

    assert (meter.register_wh(), meter.power_w) == (3_600, 3_600)
    meter.set_counting(True)
    clock.advance(3600)
    assert meter.register_wh() == 7_200


# --- Connection seam -------------------------------------------------------------------------


class _HoldAuthorize:
    """Hooks that hold every outgoing Authorize forever and let the rest through."""

    def __init__(self) -> None:
        self.held = 0

    def status_changed(self, charger: VirtualCharger, connector_id: int) -> None:
        pass

    def boot_interval(self, charger: VirtualCharger, offered: int | None) -> int | None:
        return offered

    def booted(self, charger: VirtualCharger) -> None:
        pass

    async def frame(self, charger: VirtualCharger, direction: Direction, frame: Frame) -> bool:
        if (direction, frame.action) == ("out", "Authorize"):
            self.held += 1
            await asyncio.Event().wait()
        return True

    async def after_reboot(self, charger: VirtualCharger) -> None:
        pass


async def test_a_held_frame_is_released_when_the_session_ends(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """A driver's task (not a session task) must not wait forever on a held frame."""
    hooks = _HoldAuthorize()
    charger = make_charger(sim_csms.url, time, hooks=hooks)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        driver = asyncio.create_task(charger.authorize(1, ACCEPTED_TAG))
        await wait_until(lambda: hooks.held == 1)

        charger.network_outage(30)

        with pytest.raises(ConnectionClosed):
            await driver
    assert calls(read_log(sim_csms.log_path), "Authorize") == []  # it never left
    [drop] = [r for r in read_log(sim_csms.log_path) if r.message_type == "DISCONNECTED"]
    assert drop.payload["reason"] == "network_drop"


# --- Connector lock and UnlockConnector ------------------------------------------------------


async def _charge_then_stop(time: ManualTime, csms: CsmsHarness, charger: VirtualCharger) -> None:
    await boot(time, csms, charger)
    await start_session(time, charger)
    assert charger.cable_locked(1)
    await charger.stop(1)
    await settle(time, charger, IDLE)


def _status(csms: CsmsHarness, connector_id: int) -> tuple[S | None, E | None]:
    connector = charger_state(csms).connectors[connector_id]
    return connector.status, connector.error_code


async def test_a_normal_lock_releases_at_the_end_of_the_transaction(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    charger = make_charger(sim_csms.url, time)
    async with running(charger, csms=sim_csms):
        await _charge_then_stop(time, sim_csms, charger)
        assert not charger.cable_locked(1)
        await charger.unplug(1)
        assert charger_state(sim_csms).connectors[1].status == S.available


@pytest.mark.parametrize(
    ("condition", "answer"),
    [
        (LockCondition.STUCK, UnlockStatus.unlocked),
        (LockCondition.JAMMED, UnlockStatus.unlock_failed),
    ],
)
async def test_a_lock_that_does_not_release(
    time: ManualTime, sim_csms: CsmsHarness, condition: LockCondition, answer: UnlockStatus
) -> None:
    """The cable stays in, the connector stays Finishing and reports ConnectorLockFailure
    as a warning (§4.9: an error code on a status other than Faulted). A forced unlock
    frees (and fixes) a stuck lock, and the warning ends; nothing frees a jammed one."""
    charger = make_charger(sim_csms.url, time)
    charger.set_lock_condition(1, condition)
    async with running(charger, csms=sim_csms):
        await _charge_then_stop(time, sim_csms, charger)
        with pytest.raises(SessionError, match="the cable is locked"):
            await charger.unplug(1)
        assert _status(sim_csms, 1) == (S.finishing, E.connector_lock_failure)

        result = await sim_csms.central_system.unlock_connector("CP_1", 1)

        assert result.status == answer
        if answer == UnlockStatus.unlocked:
            assert charger.lock_condition(1) == LockCondition.NORMAL
            # Reported after the answer: the same status, the warning gone.
            await wait_until(lambda: _status(sim_csms, 1) == (S.finishing, E.no_error))
            await charger.unplug(1)
            assert _status(sim_csms, 1) == (S.available, E.no_error)
        else:
            assert charger.cable_locked(1)
            assert _status(sim_csms, 1) == (S.finishing, E.connector_lock_failure)


@pytest.mark.parametrize(
    ("condition", "after_reboot"),
    [
        (LockCondition.STUCK, E.no_error),  # the power-up unlock frees it
        (LockCondition.JAMMED, E.connector_lock_failure),  # still locked: still warned
    ],
)
async def test_lock_warning_after_a_reboot(
    time: ManualTime, sim_csms: CsmsHarness, condition: LockCondition, after_reboot: E
) -> None:
    charger = make_charger(sim_csms.url, time)
    charger.set_lock_condition(1, condition)
    async with running(charger, csms=sim_csms):
        await _charge_then_stop(time, sim_csms, charger)

        await sim_csms.central_system.reset("CP_1", ResetType.soft)
        await wait_until(lambda: not charger.connected and asleep(time, 1, charger))
        assert time.advance_to_next() == REBOOT_DELAY
        await wait_until(lambda: charger.booted)
        await settle(time, charger, IDLE)

        assert _status(sim_csms, 1) == (S.finishing, after_reboot)


async def test_a_power_cut_reboots_the_charger_and_ends_its_transactions(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """No close frame, a reboot, and the StopTransaction (reason PowerLoss, the meter and
    time of the cut) delivered after the next boot: nobody asked for a Reset."""
    charger = make_charger(sim_csms.url, time)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        await start_session(time, charger)
        cut_at = time()

        charger.power_cut()
        await wait_until(lambda: not charger.connected and asleep(time, 1, charger))
        assert time.advance_to_next() == REBOOT_DELAY
        await wait_until(lambda: charger.booted)
        await settle(time, charger, IDLE)

        records = read_log(sim_csms.log_path)
        [drop] = [r for r in records if r.message_type == "DISCONNECTED"]
        assert drop.payload["reason"] == "network_drop"
        [stop] = calls(records, "StopTransaction")
        assert stop.payload["reason"] == Reason.power_loss
        assert datetime.fromisoformat(stop.payload["timestamp"]) == cut_at
        assert charger_state(sim_csms).active_transactions == {}
        assert sum(r.action == "BootNotification" for r in calls(records)) == 2


async def test_a_power_cut_needs_a_connection(time: ManualTime, sim_csms: CsmsHarness) -> None:
    charger = make_charger(sim_csms.url, time)  # never started: not connected
    with pytest.raises(SessionError, match="not connected"):
        charger.power_cut()


async def test_unlock_during_a_transaction_stops_it_just_after_the_answer(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """§5.18 wants the transaction finished before the answer. Ours goes out first (ocpp
    reads one message at a time, see VirtualCharger.unlock_connector): a known deviation."""
    charger = make_charger(sim_csms.url, time)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        await start_session(time, charger)

        result = await sim_csms.central_system.unlock_connector("CP_1", 1)
        # The stop runs after the answer, in a session task: wait for the CSMS to have it.
        await wait_until(lambda: charger_state(sim_csms).active_transactions == {})
        await settle(time, charger, IDLE)

        assert result.status == UnlockStatus.unlocked
        records = read_log(sim_csms.log_path)
        answer = next(i for i, r in enumerate(records) if r.action == "UnlockConnector"
                      and r.message_type == "CALLRESULT")  # fmt: skip
        [stop] = calls(records, "StopTransaction")
        assert stop.payload["reason"] == Reason.unlock_command
        assert answer < records.index(stop)
        assert not charger.cable_locked(1)
        await charger.unplug(1)


async def test_unlock_without_a_lock_is_not_supported(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    charger = make_charger(sim_csms.url, time)  # connectors 1 and 2
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        result = await sim_csms.central_system.unlock_connector("CP_1", 3)
        assert result.status == UnlockStatus.not_supported


# --- Reconciliation --------------------------------------------------------------------------


def _registry_with_transaction(reading_wh: int | None) -> tuple[FakeClock, Registry, int]:
    clock = FakeClock(NOW)
    registry = Registry(clock)
    registry.connect("CP_1")
    transaction_id = registry.start_transaction(
        "CP_1", 1, "T", AuthorizationStatus.accepted, meter_start=1_000, started_at=NOW
    )
    if reading_wh is not None:
        reading = MeterReading(
            timestamp=NOW + timedelta(minutes=10),
            sampled_values=[{"value": str(reading_wh), "measurand": "Energy.Active.Import.Register",
                             "unit": "Wh"}],
        )  # fmt: skip
        registry.record_meter_value("CP_1", 1, reading, transaction_id)
    clock.advance(3600)
    return clock, registry, transaction_id


def test_reconciliation_ends_at_the_last_known_reading() -> None:
    _, registry, transaction_id = _registry_with_transaction(reading_wh=1_500)

    finished = registry.reconcile_transaction("CP_1", transaction_id, "stop never received")

    assert (finished.meter_stop, finished.energy_wh) == (1_500, 500)
    assert (finished.stopped_at, finished.stop_reason) == (NOW + timedelta(minutes=10),
                                                           Reason.other)  # fmt: skip
    assert (finished.reconciled, finished.estimated) == ("stop never received", True)
    assert finished.reconciled_at == NOW + timedelta(hours=1)  # by our clock
    state = registry.get("CP_1")
    assert state is not None and state.active_transactions == {}
    with pytest.raises(UnknownTransactionError):
        registry.reconcile_transaction("CP_1", transaction_id, "again")


def test_reconciliation_without_readings_ends_at_the_start() -> None:
    _, registry, transaction_id = _registry_with_transaction(reading_wh=None)
    finished = registry.reconcile_transaction("CP_1", transaction_id, "duplicate start")
    assert (finished.meter_stop, finished.stopped_at, finished.duration_s) == (1_000, NOW, 0)


async def test_reconciliation_is_logged_and_sends_nothing(sim_csms: CsmsHarness) -> None:
    registry = sim_csms.registry
    registry.connect("CP_1")
    transaction_id = registry.start_transaction(
        "CP_1", 1, "T", AuthorizationStatus.accepted, meter_start=7, started_at=NOW
    )
    with pytest.raises(ValueError, match="needs a reason"):
        sim_csms.central_system.reconcile_transaction("CP_1", transaction_id, " ")

    sim_csms.central_system.reconcile_transaction("CP_1", transaction_id, "duplicate start")

    [line] = read_log(sim_csms.log_path)
    assert (line.message_type, line.direction, line.action) == ("RECONCILED", None, None)
    assert line.payload == {
        "transactionId": transaction_id,
        "reason": "duplicate start",
        "meterStop": 7,
        "estimated": True,
    }


# --- Maintenance schedule --------------------------------------------------------------------


def _window(charger_id: str, start: datetime, hours: int = 1) -> MaintenanceWindow:
    end = start + timedelta(hours=hours)
    return MaintenanceWindow(
        charger_id=charger_id, connector_id=1, start=start, end=end, note="maintenance visit"
    )


def test_maintenance_schedule() -> None:
    with pytest.raises(ValidationError, match="must end after it starts"):
        _window("CP_1", NOW, hours=0)
    schedule = MaintenanceSchedule()
    later, earlier, other = _window("CP_1", NOW + timedelta(hours=3)), _window("CP_1", NOW), \
        _window("CP_2", NOW)  # fmt: skip
    for window in (later, earlier, other):
        schedule.book(window)

    assert schedule.windows("CP_1") == [earlier, later]
    assert len(schedule.windows()) == 3
    assert earlier.covers(NOW) and not earlier.covers(earlier.end)
