"""Every wait goes through the injected clock: a call that gets no answer times out after
`call_timeout` of *virtual* time, however much real time passes (CLAUDE.md: reproducibility).

Each test lets real time pass while virtual time stands still: nothing may time out. Then
virtual time moves by exactly the timeout, and the call fails.
"""

import asyncio

import pytest

from fakes import CALL_TIMEOUT, CsmsHarness, fake_charger, wait_until
from manual_time import ManualTime
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.commands import CommandTimeoutError
from ocpp_ops.message_log import Direction, Frame
from session_helpers import IDLE, boot, settle
from sim import make_charger, running

TIMEOUT = 0.2  # seconds of virtual time; the test waits several times that in real time


class _LoseHeartbeatAnswers:
    """Hooks that drop the CSMS's answers to the charger's Heartbeats."""

    def __init__(self) -> None:
        self._heartbeats: set[str] = set()
        self.lost = 0

    def status_changed(self, charger: VirtualCharger, connector_id: int) -> None:
        pass

    def boot_interval(self, charger: VirtualCharger, offered: int | None) -> int | None:
        return offered

    def booted(self, charger: VirtualCharger) -> None:
        pass

    async def frame(self, charger: VirtualCharger, direction: Direction, frame: Frame) -> bool:
        if (direction, frame.message_type, frame.action) == ("out", "CALL", "Heartbeat"):
            self._heartbeats.add(str(frame.message_id))
        elif direction == "in" and frame.message_id in self._heartbeats:
            self.lost += 1
            return False
        return True

    async def after_reboot(self, charger: VirtualCharger) -> None:
        pass


async def test_a_charger_call_times_out_on_virtual_time(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    hooks = _LoseHeartbeatAnswers()
    charger = make_charger(sim_csms.url, time, hooks=hooks, call_timeout=TIMEOUT)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        time.advance_to_next()  # the first Heartbeat; its answer is lost
        await wait_until(lambda: hooks.lost == 1)

        await asyncio.sleep(5 * TIMEOUT)  # real time only
        assert charger.connected  # not timed out: virtual time has not moved

        await wait_until(lambda: time.sleeper_count == 1)  # the answer timeout, alone
        assert time.advance_to_next() == TIMEOUT
        # A timeout ends the session (§4.2 has no rule; ours: reconnect and boot again).
        await wait_until(lambda: not charger.connected)


async def test_a_csms_command_times_out_on_virtual_time(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with fake_charger(sim_csms.url) as cp:
        await cp.boot()
        cp.mode = "silent"
        command = asyncio.create_task(sim_csms.central_system.get_configuration("CP_1"))

        await asyncio.sleep(4 * CALL_TIMEOUT)  # real time only
        assert not command.done()

        await wait_until(lambda: time.sleeper_count == 1)
        assert time.advance_to_next() == CALL_TIMEOUT
        with pytest.raises(CommandTimeoutError):
            await command


async def test_an_answered_call_leaves_no_timer_behind(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """The answer timeout is a sleep of its own: once answered, it must be gone."""
    charger = make_charger(sim_csms.url, time, call_timeout=TIMEOUT)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        time.advance_to_next()  # a Heartbeat, answered
        await settle(time, charger, IDLE)
        assert time.advance_to_next() == 42  # the next Heartbeat, not a stale timeout
