"""ConnectionTimeOut (OCPP 1.6 §9.1.6, §4.9 B1 / B6): a use that starts in Preparing but
never becomes a transaction is ended by the charger. One charger "CP_1" against a real
CSMS, under virtual time.
"""

from datetime import datetime

import pytest
from ocpp.v16.enums import ChargePointStatus as S
from ocpp.v16.enums import ResetType

from fakes import ACCEPTED_TAG, CsmsHarness, wait_until
from manual_time import ManualTime
from ocpp_ops.charger.charger import SessionError, VirtualCharger
from session_helpers import CHARGING, IDLE, boot, calls, charger_state, settle
from sim import (
    REBOOT_DELAY,
    connection_timers,
    make_charger,
    no_call_in_flight,
    read_log,
    running,
)

TIMEOUT = 60  # ConnectionTimeOut default


def _sleepers(charger: VirtualCharger) -> int:
    return IDLE + charger.active_transactions + connection_timers(charger)


async def _settle(time: ManualTime, charger: VirtualCharger) -> None:
    await wait_until(
        lambda: (
            charger.queued_messages == 0
            and no_call_in_flight(charger)
            and time.sleeper_count == _sleepers(charger)
        )
    )


async def _seconds_until(
    time: ManualTime, charger: VirtualCharger, status: S, since: datetime
) -> float:
    """Wake timers one at a time until connector 1 has `status`."""
    while charger.connector(1).status != status:
        time.advance_to_next()
        await _settle(time, charger)
    return (time() - since).total_seconds()


def _csms_status(csms: CsmsHarness) -> S | None:
    return charger_state(csms).connectors[1].status


async def test_cable_without_a_tag_goes_finishing(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """§4.9 B6: "Usage was initiated (e.g. insert plug), but idTag not presented within
    timeout". Finishing until the cable is removed."""
    charger = make_charger(sim_csms.url, time)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        await charger.plug_in(1)
        await settle(time, charger, IDLE + 1)  # + the ConnectionTimeOut timer
        plugged_at = time()

        assert await _seconds_until(time, charger, S.finishing, plugged_at) == TIMEOUT
        assert _csms_status(sim_csms) == S.finishing
        assert charger.cable_plugged(1)

        await charger.unplug(1)
        await settle(time, charger, IDLE)
        assert _csms_status(sim_csms) == S.available
    assert calls(read_log(sim_csms.log_path), "StartTransaction") == []


async def test_tag_without_a_cable_goes_back_to_available(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """§4.9 B1 / §9.1.6: the driver presented a tag but never plugged in: "back to the
    original state, probably Available". The tag is forgotten."""
    charger = make_charger(sim_csms.url, time)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        await charger.authorize(1, ACCEPTED_TAG)  # tag first: Available -> Preparing
        await settle(time, charger, IDLE + 1)
        assert _csms_status(sim_csms) == S.preparing
        authorized_at = time()

        assert await _seconds_until(time, charger, S.available, authorized_at) == TIMEOUT
        assert _csms_status(sim_csms) == S.available
        await charger.plug_in(1)
        with pytest.raises(SessionError, match="no accepted idTag"):
            await charger.start(1)


async def test_tag_then_cable_starts_before_the_timeout(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    charger = make_charger(sim_csms.url, time)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        await charger.authorize(1, ACCEPTED_TAG)
        await charger.plug_in(1)  # already Preparing: no new status
        await charger.start(1)
        await settle(time, charger, CHARGING)  # the timer is gone

        assert _csms_status(sim_csms) == S.charging
    statuses = [
        r.payload["status"]
        for r in calls(read_log(sim_csms.log_path), "StatusNotification")
        if r.payload["connectorId"] == 1
    ]
    assert statuses[-2:] == ["Preparing", "Charging"]


async def test_zero_never_times_out_until_changed(time: ManualTime, sim_csms: CsmsHarness) -> None:
    """0: no timer at all (our reading; the spec does not define it). A ChangeConfiguration
    applies at once, counted from the change."""
    charger = make_charger(sim_csms.url, time, initial_config={"ConnectionTimeOut": "0"})
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        await charger.plug_in(1)
        await settle(time, charger, IDLE)  # no timer
        for _ in range(5):  # heartbeats go by, nothing else
            time.advance_to_next()
            await settle(time, charger, IDLE)
        assert _csms_status(sim_csms) == S.preparing

        result = await sim_csms.central_system.change_configuration(
            "CP_1", "ConnectionTimeOut", "30"
        )
        assert result.status.value == "Accepted"
        changed_at = time()
        await settle(time, charger, IDLE + 1)

        assert await _seconds_until(time, charger, S.finishing, changed_at) == 30
        assert _csms_status(sim_csms) == S.finishing


async def test_reboot_forgets_a_tag_without_a_cable(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """Authorizations are lost at a reboot: a connector in Preparing with no cable has
    nothing left of its use, whatever plugged_status_after_reboot says."""
    charger = make_charger(
        sim_csms.url, time, plugged_status_after_reboot=S.preparing,
        initial_config={"ConnectionTimeOut": "0"},  # only the reboot rule under test
    )  # fmt: skip
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        await charger.authorize(1, ACCEPTED_TAG)
        await charger.plug_in(2)
        await settle(time, charger, IDLE)

        await sim_csms.central_system.reset("CP_1", ResetType.soft)
        await wait_until(lambda: not charger.connected and time.sleeper_count == 1)
        assert time.advance_to_next() == REBOOT_DELAY
        await wait_until(lambda: charger.booted)
        await settle(time, charger, IDLE)

        state = charger_state(sim_csms)
        assert (state.connectors[1].status, state.connectors[2].status) == (
            S.available,
            S.preparing,  # the cable is still there
        )
