"""Helpers to run virtual chargers against a CSMS under virtual time."""

import asyncio
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from ocpp.v16.enums import ChargePointStatus

from fakes import CsmsHarness, wait_until
from ocpp_ops.charger.charger import (
    DEFAULT_MAX_POWER_W,
    KEEPALIVE_PING_SECONDS,
    LinkState,
    VirtualCharger,
)
from ocpp_ops.charger.hooks import ChargerHooks
from ocpp_ops.clock import Sleep
from ocpp_ops.csms.central_system import CentralSystem
from ocpp_ops.csms.registry import Registry
from ocpp_ops.message_log import LogRecord, MessageLog
from ocpp_ops.virtual_time import ManualTime

REBOOT_DELAY = 5.0


def connection_timers(charger: VirtualCharger) -> int:
    """ConnectionTimeOut timers running: one per connector in Preparing, unless it is 0."""
    if charger.config.connection_timeout == 0:
        return 0
    preparing = ChargePointStatus.preparing
    return sum(charger.connector(i).status == preparing for i in charger.connector_ids[1:])


def no_call_in_flight(charger: VirtualCharger) -> bool:
    """No CALL of the charger waits for its answer. Its answer timer would otherwise stand
    in, in a sleeper count, for the task that left its own sleep to make the call (the
    heartbeat, a driver): the count matches while the answer is still on its way."""
    return charger.pending_call is None


def asleep(
    time: ManualTime,
    count: int,
    *chargers: VirtualCharger,
    central_system: CentralSystem | None = None,
    answer_timer_expected: bool = False,
) -> bool:
    """Exactly `count` sleeps are pending, and none of them is the answer timer of a CALL
    that one of `chargers` has in flight, nor of a command `central_system` has sent (give
    it when something sends commands on its own, like the agent's tools). Every fixed-count
    wait goes through here: a guard test (test_sim_waits.py) refuses a bare
    `sleeper_count ==` anywhere else in tests/.

    Why: answer timeouts run on the injected clock (timed_calls.py). A task that leaves its
    sleep to make a call (the heartbeat, a driver, the transaction sender) is replaced in
    the count by its answer timer. The count alone then matches while the answer is still
    on its way, and a test that moves time at that moment moves it too early.

    answer_timer_expected=True: one of the `count` sleeps is an answer timer on purpose (a
    lost answer, a CSMS command to a silent charger, or a fault harness with its own rule
    for calls a fault dropped): no in-flight check here. Otherwise the chargers must be
    named, so the check is never skipped by accident.
    """
    if not answer_timer_expected:
        named = chargers or central_system is not None
        assert named, "asleep(): name the chargers, or say an answer timer is expected"
        if not all(no_call_in_flight(charger) for charger in chargers):
            return False
        if central_system is not None and central_system.commands_in_flight:
            return False
    return time.sleeper_count == count


def link_at_rest(charger: VirtualCharger) -> bool:
    """Waiting (asleep) or online: not connecting, booting or tearing a session down."""
    return charger.link_state in (LinkState.WAITING, LinkState.ONLINE)


def csms_agrees(charger: VirtualCharger, registry: Registry) -> bool:
    """The CSMS sees the charger connected exactly when it is: the CSMS has also finished
    with a connection the charger closed (its DISCONNECTED line is written)."""
    state = registry.get(charger.id)
    return (state.connected if state is not None else False) == charger.connected


def call_at_rest(charger: VirtualCharger, dropped: set[str], holding: int) -> bool:
    """The charger's CALL in flight, if any, is not an answer on its way: its frame (or
    its answer) was dropped by a fault, or a fault holds a frame of the charger."""
    pending = charger.pending_call
    return pending is None or pending in dropped or holding > 0


def lost_call_timers(charger: VirtualCharger, dropped: set[str]) -> int:
    """1 if the charger waits for an answer that a fault dropped: its timeout is asleep."""
    return 1 if charger.pending_call is not None and charger.pending_call in dropped else 0


def blocked_by_lost_call(charger: VirtualCharger, dropped: set[str], busy_drivers: int) -> int:
    """Tasks normally counted asleep that wait behind a lost call (one CALL at a time: the
    charger's send lock) until its timeout: the heartbeat, and drivers acting. Without a
    lost call, such tasks are in flight: 0, so the count does not match and nobody moves
    time while an answer is on its way."""
    if not lost_call_timers(charger, dropped):
        return 0
    return int(charger.heartbeat_in_call) + busy_drivers


def make_charger(
    url: str,
    time: ManualTime,
    charger_id: str = "CP_1",
    connectors: int = 2,
    seed: int = 0,
    log: MessageLog | None = None,
    max_power_w: int = DEFAULT_MAX_POWER_W,
    sleep: Sleep | None = None,
    plugged_status_after_reboot: ChargePointStatus = ChargePointStatus.finishing,
    hooks: ChargerHooks | None = None,
    initial_config: dict[str, str] | None = None,
    call_timeout: float = 2.0,
    ping_interval: float | None = KEEPALIVE_PING_SECONDS,
) -> VirtualCharger:
    return VirtualCharger(
        charger_id,
        url,
        connectors,
        now=time,
        sleep=sleep or time.sleep,
        rng=random.Random(seed),
        log=log,
        reboot_delay=REBOOT_DELAY,
        call_timeout=call_timeout,
        ping_interval=ping_interval,
        max_power_w=max_power_w,
        plugged_status_after_reboot=plugged_status_after_reboot,
        hooks=hooks,
        initial_config=initial_config,
    )


def drop_connection(charger: VirtualCharger) -> None:
    """Cut the charger's TCP connection without a close frame, like a network failure.

    Test-only access to a private attribute: real chargers have no "drop" button.
    """
    websocket = charger._websocket
    assert websocket is not None, f"{charger.id} is not connected"
    websocket.transport.abort()


@asynccontextmanager
async def running(
    charger: VirtualCharger, csms: CsmsHarness | None = None
) -> AsyncIterator[VirtualCharger]:
    """Run charger.run() in the background; stop it when the block exits.

    With `csms`, a charger still connected when stopped must close with 1001 (going away).
    On Python 3.12+, an exception raised in a session task while the session is stopped is
    replaced by CancelledError: the stop looks clean, except that the connection closes
    with 1011. This check makes such a hidden error fail the test.
    """
    task = asyncio.create_task(charger.run())
    try:
        yield charger
    except BaseException:
        await _stop(task)
        raise
    was_connected = charger.connected
    await _stop(task)
    if csms is not None and was_connected:
        await assert_closed_cleanly(csms, charger.id)


async def _stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


async def assert_closed_cleanly(csms: CsmsHarness, charger_id: str) -> None:
    """The charger's last connection to the CSMS ended with 1001 (going away)."""
    await wait_until(lambda: not _connected(csms, charger_id))
    disconnects = [
        record
        for record in read_log(csms.log_path)
        if record.message_type == "DISCONNECTED" and record.charger_id == charger_id
    ]
    assert disconnects, f"{charger_id}: no DISCONNECTED in the CSMS log"
    assert disconnects[-1].payload["close_code"] == 1001, disconnects[-1].payload


def _connected(csms: CsmsHarness, charger_id: str) -> bool:
    state = csms.registry.get(charger_id)
    return state is not None and state.connected


def read_log(path: Path) -> list[LogRecord]:
    return [LogRecord.model_validate_json(line) for line in path.read_text().splitlines()]
