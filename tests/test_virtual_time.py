"""Every wait goes through the injected clock: a call that gets no answer times out after
`call_timeout` of *virtual* time, however much real time passes (CLAUDE.md: reproducibility).

Each test lets real time pass while virtual time stands still: nothing may time out. Then
virtual time moves by exactly the timeout, and the call fails.
"""

import asyncio
import gc
from pathlib import Path
from typing import Any

import pytest
from ocpp.v16 import call
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

from fakes import (
    ACCEPTED_TAG,
    CALL_TIMEOUT,
    CsmsHarness,
    fake_charger,
    running_csms,
    wait_until,
)
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.commands import ChargerNotConnectedError, CommandTimeoutError
from ocpp_ops.message_log import Direction, Frame
from ocpp_ops.timed_calls import TimedCallsChargePoint
from ocpp_ops.virtual_time import ManualTime
from session_helpers import IDLE, boot, settle
from sim import asleep, make_charger, running

TIMEOUT = 0.2  # seconds of virtual time; the test waits several times that in real time


class _LoseHeartbeatAnswers:
    """Hooks that drop the CSMS's answers to the charger's CALLs of one action."""

    def __init__(self, action: str = "Heartbeat") -> None:
        self._action = action
        self._heartbeats: set[str] = set()
        self.lost = 0

    def status_changed(self, charger: VirtualCharger, connector_id: int) -> None:
        pass

    def boot_interval(self, charger: VirtualCharger, offered: int | None) -> int | None:
        return offered

    def booted(self, charger: VirtualCharger) -> None:
        pass

    async def frame(self, charger: VirtualCharger, direction: Direction, frame: Frame) -> bool:
        if (direction, frame.message_type, frame.action) == ("out", "CALL", self._action):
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

        # The answer timeout, alone (the heartbeat loop is inside its call): on purpose.
        await wait_until(lambda: asleep(time, 1, answer_timer_expected=True))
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

        # The command's answer timeout (the CSMS's own timer), counted on purpose.
        await wait_until(lambda: asleep(time, 1, answer_timer_expected=True))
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


async def test_a_call_failing_while_its_caller_is_cancelled_leaves_no_lost_exception() -> None:
    """The ocpp call (a task of its own) fails just as its caller is cancelled: the caller
    never reads its result, and asyncio would log "Task exception was never retrieved"."""

    class Failing(TimedCallsChargePoint):
        async def call(self, *args: Any, **kwargs: Any) -> Any:
            raise ConnectionClosedOK(None, None)  # e.g. the send hits a closed connection

    loop = asyncio.get_running_loop()
    reported: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _, context: reported.append(context))
    try:
        charge_point = Failing("CP_1", connection=None, sleep=asyncio.sleep, answer_timeout=1)
        caller = asyncio.create_task(charge_point.timed_call(call.Heartbeat()))
        await asyncio.sleep(0)  # the caller has started the call task, which is now due
        caller.cancel()  # both wake in the same iteration: the call fails, the caller ends
        with pytest.raises(asyncio.CancelledError):
            await caller
        del caller, charge_point
        await _collect_garbage()
    finally:
        loop.set_exception_handler(None)

    assert [c["message"] for c in reported] == []


async def _collect_garbage() -> None:
    """Let the loop drop its last references to finished tasks (it holds them until its
    next steps), collecting after each: what was leaked is reported by then."""
    for _ in range(3):
        await asyncio.sleep(0)
        gc.collect()


async def test_a_call_still_waiting_when_the_session_ends_fails_at_once(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    """A driver's call (not a session task: nothing cancels it with the session) waits for
    an answer that the closed session can never deliver: it fails now, not after its
    timeout. Otherwise its answer timer would outlive the session, unseen."""
    hooks = _LoseHeartbeatAnswers("Authorize")
    charger = make_charger(sim_csms.url, time, hooks=hooks, call_timeout=TIMEOUT)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        driver = asyncio.create_task(charger.authorize(1, ACCEPTED_TAG))
        await wait_until(lambda: hooks.lost == 1 and charger.pending_call is not None)
        moment = time()

        charger.network_outage(30)

        await wait_until(driver.done)  # fails fast if it waits on (frozen) virtual time
        with pytest.raises(ConnectionClosed):
            driver.result()
        assert time() == moment  # no virtual time needed
        await wait_until(lambda: not charger.connected and asleep(time, 1, charger))
        assert TIMEOUT not in time.requested[-1:]  # what sleeps is the reconnect delay


async def test_a_command_still_waiting_when_the_charger_leaves_fails_at_once(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with fake_charger(sim_csms.url) as cp:
        await cp.boot()
        cp.mode = "silent"
        command = asyncio.create_task(sim_csms.central_system.get_configuration("CP_1"))
        # Its answer timeout (the CSMS's own timer), counted on purpose.
        await wait_until(lambda: asleep(time, 1, answer_timer_expected=True))
    moment = time()  # the fake charger has closed its connection

    await wait_until(command.done)  # fails fast if it waits on (frozen) virtual time
    with pytest.raises(ChargerNotConnectedError):
        command.result()
    assert time() == moment


async def test_a_caller_cancelled_while_the_call_unwinds_stays_cancelled() -> None:
    """timed_call cancels the ocpp call and waits for it; if the caller is cancelled during
    that wait, its own cancellation must go on (not be taken for the call's)."""
    unwinding = asyncio.Event()

    class SlowToCancel(TimedCallsChargePoint):
        async def call(self, *args: Any, **kwargs: Any) -> Any:
            try:
                await asyncio.Event().wait()  # never sent, never answered
            except asyncio.CancelledError:
                unwinding.set()
                await asyncio.sleep(0)  # its cancellation takes a step
                raise

    charge_point = SlowToCancel("CP_1", connection=None, sleep=asyncio.sleep, answer_timeout=60)
    caller = asyncio.create_task(charge_point.timed_call(call.Heartbeat()))
    await asyncio.sleep(0)
    charge_point.close_calls()  # the session ends: the caller cancels the call, waits for it
    await unwinding.wait()
    caller.cancel()  # ...and is cancelled itself right then

    with pytest.raises(asyncio.CancelledError):
        await caller


@pytest.mark.parametrize("ping_interval", [None, 20.0], ids=["off", "default"])
async def test_keepalive_pings_can_be_switched_off_on_both_sides(
    time: ManualTime, tmp_path: Path, ping_interval: float | None
) -> None:
    """websockets' keepalive is a real-time timer of the library (a ping every 20 s by
    default), on the charger's side and on the CSMS's. A run on virtual time switches
    both off: nothing in it may depend on how long the machine takes."""
    log_path = tmp_path / "messages.jsonl"
    async with running_csms(time, log_path, ping_interval=ping_interval) as csms:
        charger = make_charger(csms.url, time, ping_interval=ping_interval)
        async with running(charger, csms):
            await boot(time, csms, charger)
            [server_side] = csms.server.connections
            assert server_side.ping_interval == ping_interval
            # Test-only access to the charger's connection, as sim.drop_connection().
            assert charger._websocket is not None
            assert charger._websocket.ping_interval == ping_interval
