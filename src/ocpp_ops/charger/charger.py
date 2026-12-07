"""A virtual OCPP 1.6J charge point: connects, boots, heartbeats, answers commands, reconnects."""

import asyncio
import logging
import random
from collections.abc import Callable, Collection, Coroutine, Mapping
from contextlib import suppress
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any
from urllib.parse import quote

from ocpp.exceptions import OCPPError
from ocpp.v16 import call
from ocpp.v16.datatypes import MeterValue, SampledValue
from ocpp.v16.enums import (
    AuthorizationStatus,
    AvailabilityStatus,
    AvailabilityType,
    ChargePointErrorCode,
    ChargePointStatus,
    ConfigurationStatus,
    Measurand,
    ReadingContext,
    Reason,
    RegistrationStatus,
    ResetType,
    UnitOfMeasure,
    UnlockStatus,
)
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake
from websockets.frames import CloseCode
from websockets.typing import Subprotocol

from ocpp_ops.cancellation import is_cancelling
from ocpp_ops.charger.config import ConfigStore
from ocpp_ops.charger.frames import FrameSeam
from ocpp_ops.charger.hooks import ChargerHooks
from ocpp_ops.charger.meter import EnergyMeter
from ocpp_ops.charger.protocol import ChargerChargePoint
from ocpp_ops.charger.state_machine import IN_USE, ConnectorState, check_transition
from ocpp_ops.charger.transactions import (
    UNKNOWN_TRANSACTION_ID,
    ChargerTransaction,
    QueuedMessage,
    TransactionQueue,
    TransactionRequest,
)
from ocpp_ops.clock import Clock, Sleep
from ocpp_ops.message_log import Connection, LoggingConnection, MessageLog, describe_close
from ocpp_ops.timed_calls import seeded_message_id

logger = logging.getLogger(__name__)
S = ChargePointStatus

OCPP16 = Subprotocol("ocpp1.6")
# OCPP 1.6 §4.2: if a Pending/Rejected answer has interval 0, the charger picks its own wait.
BOOT_RETRY_FALLBACK_SECONDS = 60
# The websockets library's default: a keepalive ping every 20 s of real time.
KEEPALIVE_PING_SECONDS = 20.0
BACKOFF_INITIAL_SECONDS = 1.0
BACKOFF_MAX_SECONDS = 60.0
# Each connector of an AC charger on a 3-phase 16 A supply: 3 x 230 V x 16 A ~ 11 kW.
DEFAULT_MAX_POWER_W = 11_000
# What a connector with a cable still plugged in may report after a reboot. Vendors differ;
# Finishing matches §7.7 ("a Transaction has stopped [...] e.g. the cable has not been
# removed"). Available is a firmware that forgets the cable: a realistic fault.
PLUGGED_STATUSES_AFTER_REBOOT = frozenset({S.finishing, S.preparing, S.available})
# Statuses a connector can have during one of our transactions. SuspendedEVSE is never
# entered by the simulator yet.
_TRANSACTION_STATUSES = frozenset({S.charging, S.suspended_ev})
# The stop reason of the transactions a Reset ends (§5.14).
_RESET_REASONS = {ResetType.soft: Reason.soft_reset, ResetType.hard: Reason.hard_reset}


class LinkState(StrEnum):
    """Where the charger is in its connection lifecycle. WAITING and ONLINE are at rest;
    the other two are transitions, which can look like rest for a loop iteration or two
    (a session being torn down still looks booted; a charger connecting has nothing
    asleep): an observer waiting for the charger to be at rest must wait them out."""

    # Not started yet; waiting to reconnect or to reboot; or connected and not accepted,
    # waiting to send its BootNotification again (§4.2).
    WAITING = "waiting"
    CONNECTING = "connecting"  # opening the WebSocket and booting (boot retries included)
    ONLINE = "online"  # booted
    CLOSING = "closing"  # the session is being torn down, until the charger waits


class LockCondition(StrEnum):
    """The connector's cable lock: it locks when a transaction starts and normally releases
    when it stops (UnlockConnectorOnEVSideDisconnect, §9.1)."""

    NORMAL = "normal"
    STUCK = "stuck"  # does not release by itself; a forced unlock frees it (and fixes it)
    JAMMED = "jammed"  # nothing releases it remotely


def charger_endpoint(csms_url: str, charger_id: str) -> str:
    """The URL a charger connects to: the CSMS base URL plus its identity as the last segment.

    OCPP-J 1.6 §3.1.1. The base can have a path of its own (e.g. SteVe's
    `ws://host:8180/steve/websocket/CentralSystemService`). The id is fully percent-encoded,
    "/" included, so it always stays one path segment.
    """
    return f"{csms_url.rstrip('/')}/{quote(charger_id, safe='')}"


def reconnect_delay(failures: int, rng: random.Random) -> float:
    """Seconds to wait before reconnecting: exponential backoff with seeded jitter.

    1, 2, 4, ... seconds (capped at 60) after 0, 1, 2, ... failed attempts, scaled by a
    random 50-100%. The jitter keeps a fleet from reconnecting in lockstep after a CSMS
    restart; the seeded RNG keeps runs reproducible.
    """
    ceiling = min(BACKOFF_MAX_SECONDS, BACKOFF_INITIAL_SECONDS * 2 ** min(failures, 10))
    return ceiling * rng.uniform(0.5, 1.0)


class SessionError(RuntimeError):
    """A session action (plug in, authorize, start, stop, unplug) that doesn't fit the
    connector's current state."""


class VirtualCharger:
    """One simulated charge point.

    Time, waiting and randomness are injected (`now`, `sleep`, `rng`) so tests control them
    and the same seed replays the same run. Every connector status change goes through
    set_status(): the single point where week 2's fault engine will hook in.
    """

    def __init__(
        self,
        charger_id: str,
        csms_url: str,
        number_of_connectors: int,
        *,
        now: Clock,
        sleep: Sleep,
        rng: random.Random,
        vendor: str = "OcppOps",
        model: str = "VirtualCharger",
        log: MessageLog | None = None,
        reboot_delay: float = 5.0,
        call_timeout: float = 30.0,
        ping_interval: float | None = KEEPALIVE_PING_SECONDS,
        max_power_w: int = DEFAULT_MAX_POWER_W,
        plugged_status_after_reboot: ChargePointStatus = S.finishing,
        initial_config: Mapping[str, str] | None = None,
        hooks: ChargerHooks | None = None,
    ) -> None:
        if plugged_status_after_reboot not in PLUGGED_STATUSES_AFTER_REBOOT:
            raise ValueError(f"cannot report {plugged_status_after_reboot} after a reboot")
        self.id = charger_id
        # `initial_config`: the fleet's normal configuration (fleet.yaml `charger_config`).
        self.config = ConfigStore(number_of_connectors, initial_config)
        self._endpoint = charger_endpoint(csms_url, charger_id)
        self._now = now
        self._sleep = sleep
        self._rng = rng
        self._vendor = vendor
        self._model = model
        self._log = log
        self._reboot_delay = reboot_delay
        self._call_timeout = call_timeout
        # WebSocket keepalive: a ping every so many seconds of *real* time (the websockets
        # library's own timer, not the injected clock). None: no pings, for runs on
        # virtual time, where a real-time timer has no meaning.
        self._ping_interval = ping_interval
        self._hooks = hooks  # see charger/hooks.py
        # Connector 0 is the charge point as a whole; 1..N are the physical connectors.
        self._connectors = {i: ConnectorState() for i in range(number_of_connectors + 1)}
        # Texts the firmware adds to every StatusNotification of a connector (report_texts):
        # (info, vendorErrorCode), each None when it adds nothing.
        self._status_texts: dict[int, tuple[str | None, str | None]] = {}
        # Availability asked by ChangeAvailability, per connector (0 included). It lives on
        # the charger: §4.9, Unavailable set this way "MUST be persistent across reboots".
        # It can differ from the status for a while: a change waits for the end of use.
        self._operative = dict.fromkeys(self._connectors, True)
        self._plugged_status_after_reboot = plugged_status_after_reboot
        # Charging sessions. Like the config, these live on the charger, not on a
        # connection: they carry on while offline. Every charging connector draws
        # max_power_w (no load sharing: smart charging is out of scope).
        self._max_power_w = max_power_w
        self._meters = {i: EnergyMeter(now) for i in range(1, number_of_connectors + 1)}
        self._authorized_tags: dict[int, str] = {}  # accepted idTag, until start()
        # Connectors with a cable plugged in, as the firmware knows it. A driver can present
        # a tag first and plug in after, or the other way round (§4.9 A2).
        self._plugged: set[int] = set()
        # Connectors whose cable is locked in, and how each lock behaves (hardware state:
        # kept across reboots; only a fault engine or a test changes it).
        self._locked: set[int] = set()
        self._lock_condition = dict.fromkeys(
            range(1, number_of_connectors + 1), LockCondition.NORMAL
        )
        # Until then, the network is down: connecting fails (see network_outage()).
        self._network_back_at: datetime | None = None
        self._transactions: dict[int, ChargerTransaction] = {}  # by connector
        self._queue = TransactionQueue()
        # Set while run() runs: tasks that outlive a connection (meter sampling,
        # ConnectionTimeOut timers).
        self._lifetime_tasks: asyncio.TaskGroup | None = None
        self._sampling_tasks: dict[int, asyncio.Task[None]] = {}  # by connector
        self._connection_timers: dict[int, asyncio.Task[None]] = {}  # by connector
        # Session state: set while connected, cleared when the connection ends.
        self._websocket: ClientConnection | None = None
        self._charge_point: ChargerChargePoint | None = None
        self._session_tasks: asyncio.TaskGroup | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._sender_task: asyncio.Task[None] | None = None
        self._booted = False
        # Set by an accepted Reset just before the connection is closed; run() then reboots.
        # Why the charger reboots when its session ends: the stop reason of a Reset
        # (SoftReset / HardReset) or of a power cut (PowerLoss). None: no reboot.
        self._reboot_reason: Reason | None = None
        # When the CSMS last answered one of our Heartbeats, by our clock. Kept across
        # sessions: it is "last seen" from the charger's side.
        self._last_heartbeat: datetime | None = None
        # When the last BootNotification was Accepted, by our clock.
        self._boot_time: datetime | None = None
        # Each change is made in the same step as what causes it (see LinkState).
        self._link = LinkState.WAITING
        # The heartbeat task is in a call (waiting for the send lock, sending, or waiting
        # for the answer), not asleep.
        self._heartbeat_in_call = False

    # --- State, read-only from outside ---

    def connector(self, connector_id: int) -> ConnectorState:
        return self._connectors[connector_id]

    @property
    def connector_ids(self) -> list[int]:
        """0 (the charge point as a whole) first, then 1..N."""
        return list(self._connectors)

    @property
    def connected(self) -> bool:
        return self._websocket is not None

    @property
    def booted(self) -> bool:
        return self._booted

    @property
    def last_heartbeat(self) -> datetime | None:
        return self._last_heartbeat

    @property
    def boot_time(self) -> datetime | None:
        return self._boot_time

    @property
    def link_state(self) -> LinkState:
        return self._link

    @property
    def heartbeat_in_call(self) -> bool:
        return self._heartbeat_in_call

    @property
    def pending_call(self) -> str | None:
        """The id of the CALL we are waiting an answer for, if any."""
        charge_point = self._charge_point
        return charge_point.pending_call if charge_point is not None else None

    def transaction(self, connector_id: int) -> ChargerTransaction | None:
        return self._transactions.get(connector_id)

    def cable_plugged(self, connector_id: int) -> bool:
        return connector_id in self._plugged

    def cable_locked(self, connector_id: int) -> bool:
        return connector_id in self._locked

    def lock_condition(self, connector_id: int) -> LockCondition:
        return self._lock_condition[connector_id]

    def meter_wh(self, connector_id: int) -> int:
        """The connector's Energy.Active.Import.Register now, in Wh."""
        return self._meters[connector_id].register_wh()

    @property
    def max_power_w(self) -> int:
        """What each charging connector draws, in W (no load sharing)."""
        return self._max_power_w

    @property
    def active_transactions(self) -> int:
        return len(self._transactions)

    @property
    def power_w(self) -> int:
        """Power drawn by all connectors right now, in W."""
        return sum(meter.power_w for meter in self._meters.values())

    def operative(self, connector_id: int) -> bool:
        """The availability last asked for the connector (ChangeAvailability)."""
        return self._operative[connector_id]

    @property
    def queued_messages(self) -> int:
        """Transaction-related messages not yet delivered to the CSMS."""
        return len(self._queue)

    @property
    def connection_timers(self) -> int:
        """ConnectionTimeOut timers running. Not one per connector in Preparing: a timer
        that ran out with a tag and a cable changes nothing (the start is imminent), and
        the connector stays Preparing without one."""
        return len(self._connection_timers)

    # --- Hardware and network conditions (seams for the fault engine and tests) ---

    def set_meter_counting(self, connector_id: int, counting: bool) -> None:
        """False: the energy register stops increasing, though the power is still measured
        (a broken meter). Kept across sessions and reboots, like the meter itself."""
        self._meters[connector_id].set_counting(counting)

    def set_lock_condition(self, connector_id: int, condition: LockCondition) -> None:
        if connector_id not in self._lock_condition:
            raise ValueError(f"{self.id} has no connector {connector_id}")
        self._lock_condition[connector_id] = condition

    def report_as(self, vendor: str | None = None, model: str | None = None) -> None:
        """What the charger calls itself in its next BootNotifications: identity strings
        a firmware writes (CiString20 each, OCPP 1.6 §6.4). None keeps the current one."""
        self._vendor = vendor if vendor is not None else self._vendor
        self._model = model if model is not None else self._model

    def report_texts(
        self, connector_id: int, info: str | None = None, vendor_error_code: str | None = None
    ) -> None:
        """Texts the firmware adds to every StatusNotification of this connector from now
        on: `info` when the status carries none of its own, and a vendorErrorCode
        (CiString50 each, §6.48). Free text a CSMS shows as it is."""
        if connector_id not in self._connectors:
            raise ValueError(f"{self.id} has no connector {connector_id}")
        self._status_texts[connector_id] = (info, vendor_error_code)

    def power_cut(self) -> None:
        """The charger loses power and comes back: the connection drops without a close
        frame and it reboots, as after a Hard Reset that nobody asked for. Transactions end
        with reason PowerLoss. Only while connected (offline, there is no session whose end
        starts the reboot)."""
        if self._websocket is None:
            raise SessionError(f"{self.id}: not connected, cannot simulate a power cut")
        self._reboot_reason = Reason.power_loss
        self._link = LinkState.CLOSING
        self._websocket.transport.abort()

    def network_outage(self, seconds: float) -> None:
        """The network goes down for `seconds`: the connection drops without a close frame
        (a cut cable, a lost mobile link), and connecting fails until it is back."""
        self._network_back_at = self._now() + timedelta(seconds=seconds)
        if self._websocket is not None:
            self._link = LinkState.CLOSING
            self._websocket.transport.abort()

    # --- The single path for status changes ---

    async def set_status(
        self,
        connector_id: int,
        status: ChargePointStatus,
        error_code: ChargePointErrorCode = ChargePointErrorCode.no_error,
        info: str | None = None,
    ) -> None:
        """Change a connector's status. The ONLY way a status changes.

        Checks the transition (raises InvalidTransitionError), stores the new state, then
        sends a StatusNotification if booted. While offline the change is only stored: every
        status is reported after the next boot anyway.

        A status does not overtake its connector's transaction messages queued before it
        (e.g. stop() then unplug(): Finishing, StopTransaction, Available), but waits at most
        for their first delivery attempt, never through retry backoffs. Faulted never waits:
        faults are reported at once (§3.7 lets non-transaction messages go immediately).
        """
        if asyncio.current_task() is self._sender_task:
            # The sender would wait for its own deliveries: a deadlock. It never changes
            # statuses; this keeps it that way.
            raise RuntimeError("set_status() must not be called from the transaction sender")
        if connector_id not in self._connectors:
            raise ValueError(f"{self.id} has no connector {connector_id}")
        current = self._connectors[connector_id]
        check_transition(connector_id, current.status, status, error_code)
        # Stored before any await, so nothing can interleave between check and update.
        self._connectors[connector_id] = ConnectorState(status, error_code, info)
        self._watch_connection_timeout(connector_id, previous=current.status)
        if self._hooks is not None:
            self._hooks.status_changed(self, connector_id)
        charge_point = self._charge_point
        if not self._booted or charge_point is None:
            return
        if status != S.faulted:
            earlier = self._queue.last_for(connector_id)
            if earlier is not None:
                await self._queue.wait_for_first_attempt(earlier)
            if self._charge_point is not charge_point:
                return  # the session ended while waiting: reported after the next boot
        with suppress(ConnectionClosed):  # dropped now: reported after the next boot
            await self._send_status(charge_point, connector_id)

    # --- Lifecycle ---

    async def run(self) -> None:
        """Connect, boot and serve, reconnecting forever. Cancel the task to stop.

        Meter sampling must go on while the charger is offline, so it can't run in a
        session's TaskGroup: it runs in this one, which lasts as long as run().
        """
        async with asyncio.TaskGroup() as tasks:
            self._lifetime_tasks = tasks
            try:
                await self._connect_forever()
            finally:
                # Cleared before the TaskGroup shuts down (it cancels and awaits the sampling
                # tasks next): from here on, nothing tries to add a task to it.
                self._lifetime_tasks = None
                self._sampling_tasks.clear()
                self._connection_timers.clear()

    async def _connect_forever(self) -> None:
        failures = 0
        while True:
            connected = await self._connect_and_serve()
            if self._reboot_reason is not None:
                reason, self._reboot_reason = self._reboot_reason, None
                await self._reboot(reason)
                failures = 0
                continue
            failures = 0 if connected else failures + 1
            # Waiting from here: at rest. In the same step as the sleep starts.
            self._link = LinkState.WAITING
            await self._sleep(reconnect_delay(failures, self._rng))

    async def _connect_and_serve(self) -> bool:
        """Run one connection until it ends. Returns False if we could not connect at all."""
        self._link = LinkState.CONNECTING
        if self._network_back_at is not None and self._now() < self._network_back_at:
            logger.info("%s: network down, cannot connect", self.id)
            return False
        try:
            # proxy=None: otherwise websockets picks up the system's proxy settings.
            async with connect(
                self._endpoint,
                subprotocols=[OCPP16],
                proxy=None,
                ping_interval=self._ping_interval,
            ) as websocket:
                try:
                    await self._serve(websocket)
                except asyncio.CancelledError:
                    # Stopped (e.g. Ctrl+C): close with 1001 "going away". Otherwise websockets
                    # closes with 1011 "internal error" whenever an exception leaves the block.
                    await websocket.close(CloseCode.GOING_AWAY)
                    raise
        except (OSError, InvalidHandshake, TimeoutError) as error:
            logger.info("%s: cannot connect to %s: %s", self.id, self._endpoint, error)
            return False
        return True

    async def _serve(self, websocket: ClientConnection) -> None:
        """One session, from connect to disconnect."""
        logging_connection: LoggingConnection | None = None
        connection: Connection = websocket
        if self._log is not None:
            pending_ttl = timedelta(seconds=2 * self._call_timeout)
            logging_connection = LoggingConnection(
                websocket, self.id, self._log, self._now, pending_ttl
            )
            connection = logging_connection
            logging_connection.record_event("CONNECTED", {})
        seam = None
        if self._hooks is not None:
            seam = FrameSeam(connection, self, self._hooks)
            connection = seam
        charge_point = ChargerChargePoint(
            self, connection, self._new_message_id, self._sleep, self._call_timeout
        )
        self._websocket = websocket
        self._charge_point = charge_point
        # Stays as is if the session is cancelled (Ctrl+C) instead of closed.
        close_info: dict[str, Any] = {"reason": "stopped", "close_code": None, "detail": None}
        try:
            close_info = await self._run_session(charge_point)
        finally:
            self._booted = False
            self._websocket = None
            self._charge_point = None
            self._session_tasks = None
            self._heartbeat_task = None
            self._sender_task = None
            self._queue.interrupt()  # a status waiting for the queue gives up (see set_status)
            charge_point.close_calls()  # its receive loop is over: no answer can arrive
            if seam is not None:
                seam.close()
            if logging_connection is not None:
                logging_connection.record_event("DISCONNECTED", close_info)

    async def _run_session(self, charge_point: ChargerChargePoint) -> dict[str, Any]:
        """Serve until the connection ends and return why it ended.

        A TaskGroup runs the receive loop, the boot sequence and later the heartbeat loop:
        when one fails (connection closed, CSMS silent or answering with an error), the
        others are cancelled and the session ends.
        """
        close_info: dict[str, Any] = {}
        try:
            async with asyncio.TaskGroup() as tasks:
                self._session_tasks = tasks
                tasks.create_task(self._ends_session_on_failure(charge_point.start))
                tasks.create_task(self._ends_session_on_failure(lambda: self._boot(charge_point)))
        except* ConnectionClosed as closed:
            close_info = describe_close(closed.exceptions[0])
        except* (TimeoutError, OCPPError) as failed:
            close_info = {
                "reason": "error",
                "close_code": None,
                "detail": repr(failed.exceptions[0]),
            }
        return close_info

    async def _boot(self, charge_point: ChargerChargePoint) -> None:
        request = call.BootNotification(
            charge_point_vendor=self._vendor, charge_point_model=self._model
        )
        response = await charge_point.send(request)
        while response.status != RegistrationStatus.accepted:
            # OCPP 1.6 §4.2: Pending/Rejected, send nothing else (no Heartbeat, no
            # StatusNotification) and wait at least `interval` before the next
            # BootNotification. The connection stays open, and the receive loop goes on
            # answering the CSMS's requests (GetConfiguration, ChangeConfiguration...).
            self._link = LinkState.WAITING  # at rest from here (same step as the sleep)
            await self._sleep(response.interval or BOOT_RETRY_FALLBACK_SECONDS)
            self._link = LinkState.CONNECTING
            response = await charge_point.send(request)
        # OCPP 1.6 §4.2: on Accepted, `interval` is the heartbeat interval to use (0: none
        # given, keep ours). The hook is where a firmware can do otherwise.
        interval = response.interval if response.interval > 0 else None
        if self._hooks is not None:
            interval = self._hooks.boot_interval(self, interval)
        if interval is not None:
            self.config.set_heartbeat_interval(interval)
        self._booted = True
        self._link = LinkState.ONLINE
        self._boot_time = self._now()
        for connector_id in self._connectors:  # connector 0 first, then 1..N
            await self._send_status(charge_point, connector_id)
        self._restart_heartbeat()
        # OCPP 1.6 §4.2 / §3.7: transaction messages queued while offline go out only after
        # an accepted boot, here after the statuses, then new ones as they come.
        self._sender_task = self._start_session_task(
            lambda: self._deliver_transaction_messages(charge_point)
        )
        if self._hooks is not None:
            self._hooks.booted(self)

    def _start_session_task(
        self, make: Callable[[], Coroutine[Any, Any, None]]
    ) -> asyncio.Task[None] | None:
        """Add a task to the running session: the only place that does.

        Called from session tasks (the boot sequence, the ChangeConfiguration handler).
        Starts nothing if there is no session, or if the calling task is being cancelled:
        the session is then ending, and its TaskGroup, which cancels every session task (this
        caller included), refuses new ones (RuntimeError). `make` creates the coroutine only
        after that check, so none is left un-awaited.
        """
        if self._session_tasks is None or is_cancelling():
            return None
        return self._session_tasks.create_task(self._ends_session_on_failure(make))

    async def _ends_session_on_failure(self, make: Callable[[], Coroutine[Any, Any, Any]]) -> None:
        """Run a session task. If it fails, the session ends (its TaskGroup cancels the
        rest): mark it at once, in the same step as the failure, before anything else can
        look at the charger. A task cancelled on its own (a heartbeat restart) does not.

        Takes a factory, called here: a task cancelled before its first step never starts
        this coroutine, so no inner coroutine may exist yet (it would never be awaited)."""
        try:
            await make()
        except Exception:
            self._link = LinkState.CLOSING
            raise

    def _restart_heartbeat(self) -> None:
        """(Re)start the heartbeat loop with the current HeartbeatInterval; 0 means none."""
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            self._heartbeat_task = None
        charge_point = self._charge_point
        if not self._booted or charge_point is None or self.config.heartbeat_interval == 0:
            return
        self._heartbeat_task = self._start_session_task(lambda: self._heartbeat_loop(charge_point))

    async def _heartbeat_loop(self, charge_point: ChargerChargePoint) -> None:
        while True:
            await self._sleep(self.config.heartbeat_interval)
            self._heartbeat_in_call = True
            try:
                await charge_point.send(call.Heartbeat())
            finally:
                self._heartbeat_in_call = False
            self._last_heartbeat = self._now()

    async def _send_status(self, charge_point: ChargerChargePoint, connector_id: int) -> None:
        state = self._connectors[connector_id]
        info, vendor_error_code = self._status_texts.get(connector_id, (None, None))
        await charge_point.send(
            call.StatusNotification(
                connector_id=connector_id,
                error_code=state.error_code,
                status=state.status,
                info=state.info if state.info is not None else info,
                vendor_error_code=vendor_error_code,
                timestamp=self._now().isoformat(),
            )
        )

    def _new_message_id(self) -> str:
        """An id drawn from the charger's seeded RNG, so the same seed gives the same ids."""
        return seeded_message_id(self._rng)

    # --- Charging sessions: what a driver and an EV do at the charger ---
    #
    # Status changes go through set_status() like any other. Normal flow on a connector:
    # plug_in (Available -> Preparing), authorize, start (-> Charging), stop (-> Finishing),
    # unplug (-> Available). A driver may also present the tag first, then plug in.

    async def plug_in(self, connector_id: int) -> None:
        """A cable is plugged in: Available -> Preparing (OCPP 1.6 §4.9 A2), or, after a
        tag presented first, the use goes on in Preparing."""
        self._require_status(connector_id, {S.available, S.preparing})
        if connector_id in self._plugged:
            raise SessionError(f"{self.id}: connector {connector_id} already has a cable")
        self._plugged.add(connector_id)
        if self._connectors[connector_id].status == S.available:
            await self.set_status(connector_id, S.preparing)

    async def authorize(self, connector_id: int, id_tag: str) -> AuthorizationStatus:
        """The driver presents an idTag, before or after plugging in; the CSMS decides
        (Authorize, §4.1).

        Accepted: the tag is kept until start(); presented first, it starts the use:
        Available -> Preparing (§4.9 A2). Not Accepted: nothing starts, and a use in
        progress ends (back to Available, or Unavailable if that change was scheduled). The
        spec has no rule for this case; we end the intended usage (§4.9 B1). Needs a
        connection: there is no local authorization list or cache.
        """
        usable = {S.available, S.preparing}
        self._require_status(connector_id, usable)
        charge_point = self._charge_point
        if not self._booted or charge_point is None:
            raise SessionError(f"{self.id}: offline, cannot authorize {id_tag}")
        response = await charge_point.send(call.Authorize(id_tag=id_tag))
        status = AuthorizationStatus(response.id_tag_info["status"])
        self._require_status(connector_id, usable)  # it may have changed while we waited
        in_use = self._connectors[connector_id].status == S.preparing
        if status != AuthorizationStatus.accepted:
            if in_use:
                await self._end_use(connector_id)
            return status
        self._authorized_tags[connector_id] = id_tag
        if not in_use:
            await self.set_status(connector_id, S.preparing)
        return status

    async def start(self, connector_id: int) -> ChargerTransaction:
        """Charging starts: Preparing -> Charging (§4.9 B3), StartTransaction queued.
        Needs both an accepted tag and a cable."""
        self._require_status(connector_id, {S.preparing})
        id_tag = self._authorized_tags.get(connector_id)
        if id_tag is None:
            raise SessionError(f"{self.id}: connector {connector_id} has no accepted idTag")
        if connector_id not in self._plugged:
            raise SessionError(f"{self.id}: connector {connector_id} has no cable plugged in")
        if self._lifetime_tasks is None:
            raise SessionError(f"{self.id}: not running")
        del self._authorized_tags[connector_id]
        meter = self._meters[connector_id]
        transaction = ChargerTransaction(connector_id, id_tag, meter.register_wh(), self._now())
        self._transactions[connector_id] = transaction
        meter.set_power(self._max_power_w)
        self._locked.add(connector_id)
        self._restart_sampling(connector_id)
        request = call.StartTransaction(
            connector_id=connector_id,
            id_tag=id_tag,
            meter_start=transaction.meter_start,
            timestamp=transaction.started_at.isoformat(),
        )
        try:
            await self.set_status(connector_id, S.charging)
        finally:
            # Queued after the status report, so the wire order is always StatusNotification
            # then StartTransaction (see _queue). In `finally`: the transaction has started
            # even if the status report failed.
            self._queue_message(transaction, request)
        return transaction

    async def stop(self, connector_id: int, reason: Reason = Reason.local) -> None:
        """The driver stops charging (Local: tag presented again, stop button):
        Charging -> Finishing (§4.9 C6), StopTransaction queued. The cable is still in."""
        if reason != Reason.local:
            raise ValueError(f"stop() only implements reason Local, not {reason}")
        await self._stop_transaction(connector_id, reason)

    async def ev_suspend(self, connector_id: int) -> None:
        """The EV stops drawing power (battery full, or its own charging schedule):
        Charging -> SuspendedEV (§4.9 C4). The transaction goes on, and so do the samples:
        power 0, a flat energy register."""
        self._require_status(connector_id, {S.charging})
        self._meters[connector_id].set_power(0)
        await self.set_status(connector_id, S.suspended_ev)

    async def unplug(self, connector_id: int) -> None:
        """The cable is removed. During a transaction, that is the EV side disconnecting:
        StopTransaction with reason EVDisconnected, Charging (or SuspendedEV) -> Finishing ->
        Available (or Unavailable, if that change was scheduled).

        §4.9 (StopTransactionOnEVSideDisconnect=true): a Finishing status "SHOULD be send",
        with info "EV side disconnected". The table also allows Charging -> Available (C1);
        we go through Finishing, as that paragraph describes.
        """
        self._require_status(connector_id, {S.preparing, *_TRANSACTION_STATUSES, S.finishing})
        if connector_id not in self._plugged:
            raise SessionError(f"{self.id}: connector {connector_id} has no cable plugged in")
        if connector_id in self._transactions:
            await self._stop_transaction(
                connector_id, Reason.ev_disconnected, info="EV side disconnected"
            )
        if connector_id in self._locked:
            # The lock did not release: the cable stays in, the connector stays Finishing.
            raise SessionError(f"{self.id}: connector {connector_id}: the cable is locked")
        await self._end_use(connector_id)

    async def _end_use(self, connector_id: int) -> None:
        """The connector is free again: Available, then any scheduled availability change.
        Whatever the firmware knew of the use (cable, tag) is gone.

        From Finishing, a scheduled Unavailable is applied directly (§4.9 F8), so the
        connector is never shown Available to a new driver in between. Preparing has no
        direct path to Unavailable (B8 is empty): Available first, then Unavailable.
        """
        self._plugged.discard(connector_id)
        self._locked.discard(connector_id)
        self._authorized_tags.pop(connector_id, None)
        status = self._connectors[connector_id].status
        direct = status == S.finishing and not self._operative[connector_id]
        await self.set_status(connector_id, S.unavailable if direct else S.available)
        await self.apply_availability()

    async def _stop_transaction(
        self, connector_id: int, reason: Reason, info: str | None = None
    ) -> None:
        transaction = self._transactions.get(connector_id)
        if transaction is None:
            raise SessionError(f"{self.id}: no transaction on connector {connector_id}")
        self._require_status(connector_id, _TRANSACTION_STATUSES)
        del self._transactions[connector_id]
        self._restart_sampling(connector_id)  # no transaction any more: just stops it
        meter = self._meters[connector_id]
        meter.set_power(0)
        if self._lock_condition[connector_id] == LockCondition.NORMAL:
            self._locked.discard(connector_id)  # before the status: Finishing, unlocked
        # A lock that did not release is reported with the status, as a warning: the status
        # is Finishing, not Faulted (§4.9: an error code on another status than Faulted is a
        # warning; §7.6 ConnectorLockFailure: "Failure to lock or unlock connector").
        error_code = (
            ChargePointErrorCode.connector_lock_failure
            if connector_id in self._locked
            else ChargePointErrorCode.no_error
        )
        request = call.StopTransaction(
            meter_stop=meter.register_wh(),
            timestamp=self._now().isoformat(),
            transaction_id=UNKNOWN_TRANSACTION_ID,  # placeholder, set when sent
            reason=reason,
            # "The identifier which requested to stop" (§6.49): the driver's tag when they
            # stop it themselves; nobody presented one when the EV side disconnected.
            id_tag=transaction.id_tag if reason == Reason.local else None,
        )
        try:
            await self.set_status(connector_id, S.finishing, error_code, info)
        finally:
            self._queue_message(transaction, request)

    def _require_status(self, connector_id: int, allowed: Collection[ChargePointStatus]) -> None:
        if connector_id not in self._meters:
            raise ValueError(f"{self.id} has no connector {connector_id}")
        status = self._connectors[connector_id].status
        if status not in allowed:
            raise SessionError(f"{self.id}: connector {connector_id} is {status.value}")

    # --- ConnectionTimeOut ---

    def _watch_connection_timeout(self, connector_id: int, previous: ChargePointStatus) -> None:
        """Called by set_status(): entering Preparing starts the ConnectionTimeOut timer,
        leaving it cancels the timer. A re-report of Preparing keeps the running one."""
        status = self._connectors[connector_id].status
        if status == S.preparing and previous == S.preparing:
            return
        self._stop_connection_timer(connector_id)
        if status == S.preparing:
            self._start_connection_timer(connector_id)

    def _stop_connection_timer(self, connector_id: int) -> None:
        timer = self._connection_timers.pop(connector_id, None)
        if timer is not None:
            timer.cancel()

    def _start_connection_timer(self, connector_id: int) -> None:
        """A timer in run()'s TaskGroup, like sampling: it runs offline too."""
        if self._lifetime_tasks is None or self.config.connection_timeout == 0:
            return
        self._connection_timers[connector_id] = self._lifetime_tasks.create_task(
            self._connection_timeout(connector_id)
        )

    async def _connection_timeout(self, connector_id: int) -> None:
        """Preparing for ConnectionTimeOut seconds without the transaction starting. §4.9
        has one transition for each half of the use that is missing:

        - a tag but no cable: the intended usage ends (B1, §9.1.6 "back to the original
          state, probably Available"), or Unavailable if that change was scheduled;
        - a cable but no tag: Finishing (B6, "idTag not presented within timeout") until
          the cable is removed.

        With both, the transaction is about to start: nothing to cancel.
        """
        await self._sleep(self.config.connection_timeout)
        # Done: the status change below must not cancel this very task.
        self._connection_timers.pop(connector_id, None)
        cable = connector_id in self._plugged
        if cable == (connector_id in self._authorized_tags):
            return  # both (about to start), or neither (not a use we know of)
        try:
            if cable:
                await self.set_status(connector_id, S.finishing)
            else:
                await self._end_use(connector_id)
        except (TimeoutError, OCPPError) as error:
            # The status is stored before it is reported: the next boot reports it. Not a
            # session task, so a failed report must not end the charger's run.
            logger.warning("%s: connection timeout not reported: %r", self.id, error)

    # --- Transaction-related messages ---

    def _queue_message(self, transaction: ChargerTransaction, request: TransactionRequest) -> None:
        """Every transaction-related message goes through the queue, online or not.

        Callers queue *after* their own StatusNotification has been answered, so on the
        wire the status comes first (start: Charging then StartTransaction).
        """
        self._queue.put(QueuedMessage(transaction, request))

    async def _deliver_transaction_messages(self, charge_point: ChargerChargePoint) -> None:
        """Send queued messages one at a time, oldest first, for as long as the session lasts.

        OCPP 1.6 §3.7.1: when the CSMS fails to process a message, resend it after
        TransactionMessageRetryInterval x the transmissions so far, and give up after
        TransactionMessageAttempts transmissions.
        """
        while True:
            message = await self._queue.first()
            try:
                # send() re-raises a cancellation that ocpp swallowed (Python 3.11): the
                # message then stays queued instead of being marked delivered.
                response = await charge_point.send(message.payload())
            except OCPPError as error:
                # OCPP-J errata 3.2: a CALLERROR is how a CSMS reports "failure to process".
                self._queue.mark_attempted(message)
                logger.warning("%s: CSMS failed to process %s: %r", self.id, message, error)
                if not self._give_up_after_failure(message):
                    await self._back_off(message)
                continue
            except TimeoutError:
                # No answer counts as a failure too (§4.8, §4.10: the charger "will try the
                # same message again"). Like any timeout it ends the session; the message is
                # resent after the next boot.
                self._queue.mark_attempted(message)
                self._give_up_after_failure(message)
                raise
            # Anything else ends the session without counting an attempt: a cancellation (the
            # session's TaskGroup stopping this task) or ConnectionClosed (its send failed).
            # The CSMS may never have had it: it stays first in the queue, resent after the
            # next boot (§3.7). close_calls() never reaches this task: it runs once the
            # session's tasks have all been cancelled.
            self._queue.mark_attempted(message)
            self._queue.drop_first()
            self._on_delivered(message, response)

    async def _back_off(self, message: QueuedMessage) -> None:
        """Wait before resending: TransactionMessageRetryInterval x failures so far. Statuses
        waiting for the queue go out meanwhile (see set_status)."""
        self._queue.set_backing_off(True)
        try:
            await self._sleep(self.config.transaction_message_retry_interval * message.failures)
        finally:
            self._queue.set_backing_off(False)

    def _give_up_after_failure(self, message: QueuedMessage) -> bool:
        """Count a failed transmission of the first queued message. True if dropped."""
        message.failures += 1
        if message.failures < max(1, self.config.transaction_message_attempts):
            return False
        self._queue.drop_first()
        logger.warning("%s: giving up on %s", self.id, message)
        if isinstance(message.request, call.StartTransaction):
            # Errata 3.18: no transactionId will ever come; later messages use -1.
            message.transaction.transaction_id = UNKNOWN_TRANSACTION_ID
        return True

    def _on_delivered(self, message: QueuedMessage, response: Any) -> None:
        if not isinstance(message.request, call.StartTransaction):
            return
        message.transaction.transaction_id = response.transaction_id
        status = response.id_tag_info["status"]
        if status != AuthorizationStatus.accepted:
            # §3.5.4 StopTransactionOnInvalidId is not implemented yet: we keep charging.
            logger.warning(
                "%s: transaction %s started with idTag status %s; charging continues",
                self.id,
                response.transaction_id,
                status,
            )

    # --- Meter sampling ---

    def _restart_sampling(self, connector_id: int) -> None:
        """(Re)start periodic MeterValues for the connector's transaction, from now.

        Sampling tasks live in run()'s TaskGroup, not the session's: they go on offline. No
        is_cancelling() check here, unlike session tasks: a session task being cancelled
        (connection lost) must still be able to restart sampling. run() clears
        _lifetime_tasks before its TaskGroup shuts down, so a closed group is never used.
        """
        old = self._sampling_tasks.pop(connector_id, None)
        if old is not None:
            old.cancel()
        transaction = self._transactions.get(connector_id)
        if transaction is None or self._lifetime_tasks is None:
            return
        if self.config.meter_value_sample_interval == 0:
            return  # §9.1: 0 means "no sampled data should be transmitted"
        self._sampling_tasks[connector_id] = self._lifetime_tasks.create_task(
            self._sampling_loop(transaction, since=self._now())
        )

    async def _sampling_loop(self, transaction: ChargerTransaction, since: datetime) -> None:
        """A sample every MeterValueSampleInterval from `since` (§9.1: "from the start of
        the charging transaction"), or from the interval change.

        Each wait is computed from that schedule, not "interval after the last wake-up", so
        however late the task starts or wakes, samples stay on time and don't drift.
        """
        interval = timedelta(seconds=self.config.meter_value_sample_interval)
        next_sample = since + interval
        while True:
            await self._sleep(max(0.0, (next_sample - self._now()).total_seconds()))
            self._queue_message(transaction, self._meter_values(transaction.connector_id))
            next_sample += interval

    def _meter_values(self, connector_id: int) -> call.MeterValues:
        """A periodic sample of what MeterValuesSampledData lists."""
        meter = self._meters[connector_id]
        sampled = []
        for measurand in self.config.sampled_measurands:
            if measurand == Measurand.energy_active_import_register:
                value, unit = meter.register_wh(), UnitOfMeasure.wh
            else:  # Power.Active.Import, the only other one the config accepts
                value, unit = meter.power_w, UnitOfMeasure.w
            sampled.append(
                SampledValue(
                    value=str(value),
                    context=ReadingContext.sample_periodic,
                    measurand=measurand,
                    unit=unit,  # explicit: without it a reading means Wh (§7.43)
                )
            )
        return call.MeterValues(
            connector_id=connector_id,
            meter_value=[MeterValue(timestamp=self._now().isoformat(), sampled_value=sampled)],
            transaction_id=UNKNOWN_TRANSACTION_ID,  # placeholder, set when sent
        )

    # --- Called by the protocol handlers ---

    def change_configuration(self, key: str, value: str) -> ConfigurationStatus:
        status = self.config.change(key, value)
        if status != ConfigurationStatus.accepted:
            return status
        # These take effect now, not after the current wait.
        if key == "HeartbeatInterval":
            self._restart_heartbeat()
        if key == "MeterValueSampleInterval":
            for connector_id in self._transactions:
                self._restart_sampling(connector_id)
        if key == "ConnectionTimeOut":
            # From the change, like the other two: the spec does not say.
            for connector_id in self.connector_ids[1:]:
                if self._connectors[connector_id].status == S.preparing:
                    self._stop_connection_timer(connector_id)
                    self._start_connection_timer(connector_id)
        return status

    def change_availability(
        self, connector_id: int, availability: AvailabilityType
    ) -> AvailabilityStatus:
        """Record a ChangeAvailability request and return the answer (§5.2).

        Only records: the status changes are made by apply_availability(), called once the
        answer has been sent, so the CSMS gets the answer before the StatusNotification.
        Also the charger's local maintenance path (a technician on site), with no CSMS.

        Connector 0 means the charge point and all its connectors (§5.2). Accepted if every
        connector concerned can change now (or already is as asked), Scheduled if one is in
        use: §5.2 says so for a transaction in progress; we also schedule for Preparing and
        Finishing, which have no direct path to Unavailable in the §4.9 table. A Faulted
        connector stays Faulted (Accepted, recorded for when the fault clears).
        """
        if connector_id not in self._connectors:
            return AvailabilityStatus.rejected
        operative = availability == AvailabilityType.operative
        concerned = self.connector_ids if connector_id == 0 else [connector_id]
        for i in concerned:
            self._operative[i] = operative
        if any(self._waits_for_end_of_use(i) for i in concerned):
            return AvailabilityStatus.scheduled
        return AvailabilityStatus.accepted

    def apply_availability_later(self) -> None:
        """Apply recorded availability changes in a session task (from a protocol handler,
        which must not wait for its own StatusNotifications)."""
        self._start_session_task(self.apply_availability)

    async def apply_availability(self) -> None:
        """Bring every connector's status in line with its requested availability, except
        connectors in use: they change at the end of use (see _end_use). Works offline too:
        the statuses are then reported by the next boot.

        Connector 0 changes last, once no connector 1..N still has a change waiting: with a
        session in progress, a Scheduled charge-point-wide change is not done yet.
        """
        for i in self.connector_ids[1:]:
            if self._needs_change(i) and not self._waits_for_end_of_use(i):
                await self.set_status(i, S.available if self._operative[i] else S.unavailable)
        waiting = any(self._needs_change(i) for i in self.connector_ids[1:])
        if self._needs_change(0) and not waiting:
            await self.set_status(0, S.available if self._operative[0] else S.unavailable)

    def _needs_change(self, connector_id: int) -> bool:
        """The status doesn't match the requested availability (Faulted is left alone)."""
        status = self._connectors[connector_id].status
        if self._operative[connector_id]:
            return status == S.unavailable
        return status not in (S.unavailable, S.faulted)

    def _waits_for_end_of_use(self, connector_id: int) -> bool:
        return self._needs_change(connector_id) and self._connectors[connector_id].status in IN_USE

    async def clear_fault(self, connector_id: int) -> None:
        """The error condition behind a Faulted connector is gone: back to Available, or to
        Unavailable if that is the requested availability (a ChangeAvailability received
        while Faulted was recorded and waits for this, §4.9 I1 / I8). Does nothing if the
        connector is not Faulted."""
        if self._connectors[connector_id].status != S.faulted:
            return
        await self.set_status(
            connector_id, S.available if self._operative[connector_id] else S.unavailable
        )

    def unlock_connector(self, connector_id: int) -> UnlockStatus:
        """UnlockConnector (§5.18): a forced unlock, e.g. asked by a help desk for a driver
        who cannot remove the cable. Returns the answer.

        A transaction on the connector is stopped first (reason UnlockCommand), but in a
        session task after the answer (unlock_later): **a deviation** from §5.18, which
        wants the transaction finished before the answer. ocpp reads one message at a time
        and waits for a handler before reading the next, so a handler that waited for its
        own StatusNotification / StopTransaction answers would block forever.
        """
        if connector_id not in self._meters:
            return UnlockStatus.not_supported  # no lock there (connector 0, or unknown)
        if self._lock_condition[connector_id] == LockCondition.JAMMED:
            return UnlockStatus.unlock_failed
        if connector_id not in self._transactions:
            self._force_unlock(connector_id)
        return UnlockStatus.unlocked

    def unlock_later(self, connector_id: int) -> None:
        """After the UnlockConnector answer: stop a transaction in progress and unlock, or
        report that the lock failure is over."""
        if connector_id in self._transactions:
            self._start_session_task(lambda: self._stop_and_unlock(connector_id))
        elif self._lock_failure_is_over(connector_id):
            self._start_session_task(lambda: self._report_lock_released(connector_id))

    async def _stop_and_unlock(self, connector_id: int) -> None:
        # Unlock first (a jammed lock stays as it is): the stop then reports Finishing with
        # the lock's real state.
        if self._lock_condition[connector_id] != LockCondition.JAMMED:
            self._force_unlock(connector_id)
        if connector_id in self._transactions:  # it may have ended since the answer
            await self._stop_transaction(connector_id, Reason.unlock_command)

    def _lock_failure_is_over(self, connector_id: int) -> bool:
        """The connector still reports the lock warning, but the lock has been released."""
        state = self._connectors.get(connector_id)
        return (
            state is not None
            and state.status != S.faulted
            and state.error_code == ChargePointErrorCode.connector_lock_failure
            and connector_id not in self._locked
        )

    async def _report_lock_released(self, connector_id: int) -> None:
        """The same status again, with NoError: the warning is over (a re-report, §4.9)."""
        if self._lock_failure_is_over(connector_id):
            await self.set_status(connector_id, self._connectors[connector_id].status)

    def _force_unlock(self, connector_id: int) -> None:
        """A forced unlock frees a stuck lock, and the mechanism works normally again."""
        self._locked.discard(connector_id)
        self._lock_condition[connector_id] = LockCondition.NORMAL

    def reset_later(self, reset_type: ResetType) -> None:
        """Start an accepted Reset, once its answer has been sent (protocol @after handler).

        It runs as a session task, tracked and cancelled with the session, rather than in
        the untracked task ocpp creates for an async @after handler.
        """
        self._start_session_task(lambda: self._reset(reset_type))

    async def _reset(self, reset_type: ResetType) -> None:
        """Close the connection to reboot; run() then calls _reboot().

        §5.14 (as rewritten by errata 3.36): before a soft reset, stop ongoing transactions
        gracefully and send their StopTransaction; one that gets no answer stays queued. A
        hard reset restarts at once: the StopTransaction is sent after the reboot.
        """
        logger.info("%s: %s reset", self.id, reset_type.value)
        # Recorded first: if the session ends while the soft reset stops transactions (e.g.
        # a StopTransaction times out), run() still reboots instead of just reconnecting.
        self._reboot_reason = _RESET_REASONS[reset_type]
        if reset_type == ResetType.soft:
            for connector_id in list(self._transactions):
                await self._stop_transaction(connector_id, Reason.soft_reset)
            for connector_id in self.connector_ids[1:]:
                stop = self._queue.last_for(connector_id)
                if stop is not None:
                    await self._queue.wait_for_first_attempt(stop)
        if self._websocket is not None:
            self._link = LinkState.CLOSING
            await self._websocket.close()

    async def _reboot(self, reason: Reason) -> None:
        """The simulated reboot, offline, between the reset (or the power cut) and the next
        connection.

        Hard reset, power cut: transactions end without a word to the CSMS. Each one's
        StopTransaction (reason HardReset or PowerLoss, meter and time of the reset) waits in
        the queue, which is non-volatile, and goes out after the next accepted boot (§5.14).
        Then the restart:
        authorizations in progress are lost; config, queue, meters and requested
        availability are kept. A connector with a cable still plugged in reports
        `plugged_status_after_reboot`; one in use without a cable (a tag presented, now
        lost) is Available. Availability changes that were waiting are then applied. All of
        it is reported by the boot's StatusNotifications.
        """
        for connector_id in list(self._transactions):
            # Soft: already stopped before the reset, unless one started in between.
            await self._stop_transaction(connector_id, reason)
        self._authorized_tags.clear()
        self._link = LinkState.WAITING  # waiting from here (same step as the sleep starts)
        await self._sleep(self._reboot_delay)
        if self._hooks is not None:
            await self._hooks.after_reboot(self)
        for connector_id in list(self._locked):
            # At power-up the firmware tries to unlock connectors with no transaction (they
            # were all stopped above): a stuck lock is freed, a jammed one is not.
            if self._lock_condition[connector_id] != LockCondition.JAMMED:
                self._force_unlock(connector_id)
        after = self._plugged_status_after_reboot
        for connector_id in self.connector_ids[1:]:
            # Only Preparing and Finishing are left: every transaction was stopped above.
            status = self._connectors[connector_id].status
            if status not in IN_USE:
                continue
            if connector_id in self._plugged and after != S.available:
                # Still locked after the power-up attempt (jammed): the warning stays.
                locked = connector_id in self._locked
                error_code = (
                    ChargePointErrorCode.connector_lock_failure
                    if locked
                    else ChargePointErrorCode.no_error
                )
                if (status, self._connectors[connector_id].error_code) != (after, error_code):
                    await self.set_status(connector_id, after, error_code)
                continue
            # No cable, or a firmware that forgets it: nothing is left of the use.
            self._plugged.discard(connector_id)
            await self.set_status(connector_id, S.available)
        await self.apply_availability()
