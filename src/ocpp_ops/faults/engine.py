"""The fault engine: injects a scenario's faults into running virtual chargers.

It acts on a charger only through its public methods and its hooks (charger/hooks.py): the
charger has no fault logic of its own. What it injected, when and how is ground truth: it
stays here and in the result file, never in the CSMS registry or the JSONL log.
"""

import asyncio
import hashlib
import logging
import random
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from ocpp.exceptions import OCPPError

from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.clock import Clock, Sleep
from ocpp_ops.csms.maintenance import MaintenanceSchedule
from ocpp_ops.csms.registration import Registrations
from ocpp_ops.faults.catalog import FAULTS, Fault, InjectionFailedError
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.message_log import Direction, Frame

logger = logging.getLogger(__name__)


def fault_seed(seed: int, entry: FaultEntry) -> int:
    """The seed of one placed fault's RNG. Its own stream, like each charger's and each
    driver's: adding a fault somewhere changes nothing elsewhere."""
    key = f"{seed}/{entry.charger}/fault/{entry.fault}/{entry.connector}"
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big")


@dataclass
class Placed:
    """One fault of the scenario, and when it was actually injected."""

    entry: FaultEntry
    fault: Fault
    # By the engine's clock. Can be later than `at` after the first boot: a fault may wait
    # until it can be injected (B1 waits for its connector to be free). None: not injected.
    injected_at: datetime | None = None
    # When its charger's first BootNotification was accepted: `at` counts from there.
    first_boot_at: datetime | None = None


class FaultEngine:
    """Implements ChargerHooks for every charger it is given to, and the Waits a fault that
    goes on after its injection uses (faults/catalog.py)."""

    def __init__(
        self,
        entries: Sequence[FaultEntry],
        seed: int,
        now: Clock,
        sleep: Sleep,
        maintenance: MaintenanceSchedule | None = None,
        registrations: Registrations | None = None,
    ) -> None:
        """`maintenance`: the CSMS's schedule, where faults book planned maintenance (N2,
        B5). `registrations`: the CSMS's list of chargers not accepted yet, where a fault
        has its charger held (A5). Each is required only by the faults that use it."""
        self.placed = [
            Placed(
                entry,
                FAULTS[entry.fault](
                    entry.charger,
                    entry.connector,
                    entry.params,
                    random.Random(fault_seed(seed, entry)),
                    now,
                ),
            )
            for entry in entries
        ]
        self._now = now
        self._sleep = sleep
        self._maintenance = maintenance
        self._registrations = registrations
        # When each charger's first BootNotification was accepted: `at` counts from there.
        self.first_boot: dict[str, datetime] = {}
        # Events of faults waiting for a charger to be ready, set at each status change and
        # at each boot. A list, woken in the order they started waiting: a set of Events
        # iterates in the order of their memory addresses, so two faults due at the same
        # instant on one charger would go in another order from one run to the next.
        self._waiting: dict[str, list[asyncio.Event]] = defaultdict(list)
        # For virtual-time runs: an engine is settled when no fault is sleeping (until its
        # time, or between two steps) and none is in the middle of an injection.
        self.timers = 0
        self.injecting = 0
        # Frames a fault is holding right now, per charger (charger/frames.py): the task
        # that sent one is blocked, not asleep.
        self.holding: dict[str, int] = defaultdict(int)
        # Ids of the frames a fault dropped, per charger: a CALL of the charger whose CALL
        # or answer is among them will never be answered (it waits for its timeout).
        self.dropped: dict[str, set[str]] = defaultdict(set)

    @property
    def quiet_chargers(self) -> frozenset[str]:
        """Chargers that must get no drivers (no-fault "quiet charger")."""
        return frozenset(p.entry.charger for p in self.placed if p.fault.quiet)

    @property
    def reserved_connectors(self) -> frozenset[tuple[str, int]]:
        """(charger, connector) pairs that must get no usage driver: the connector of every
        connector-level fault. One rule: a random driver can then neither delay an
        injection (a fault that waits for its connector to be free) nor stand in for the
        session a fault plays itself."""
        return frozenset(
            (p.entry.charger, p.entry.connector)
            for p in self.placed
            if p.entry.connector is not None
        )

    # --- ChargerHooks ---

    def status_changed(self, charger: VirtualCharger, connector_id: int) -> None:
        self._wake(charger.id)

    def boot_interval(self, charger: VirtualCharger, offered: int | None) -> int | None:
        for fault in self._injected_on(charger.id):
            offered = fault.boot_interval(charger, offered)
        return offered

    def booted(self, charger: VirtualCharger) -> None:
        self.first_boot.setdefault(charger.id, self._now())
        self._wake(charger.id)

    async def frame(self, charger: VirtualCharger, direction: Direction, frame: Frame) -> bool:
        for fault in self._injected_on(charger.id):
            self.holding[charger.id] += 1
            try:
                allowed = await fault.frame(charger, direction, frame)
            finally:
                self.holding[charger.id] -= 1
            if not allowed:
                if frame.message_id is not None:
                    self.dropped[charger.id].add(frame.message_id)
                return False
        return True

    async def after_reboot(self, charger: VirtualCharger) -> None:
        for fault in self._injected_on(charger.id):
            await fault.after_reboot(charger)

    def _injected_on(self, charger_id: str) -> list[Fault]:
        return [
            p.fault
            for p in self.placed
            if p.entry.charger == charger_id and p.injected_at is not None
        ]

    def _wake(self, charger_id: str) -> None:
        for event in self._waiting.get(charger_id, ()):
            event.set()

    # --- Waits ---

    async def sleep(self, seconds: float) -> None:
        self.timers += 1
        try:
            await self._sleep(seconds)
        finally:
            self.timers -= 1

    async def until(self, charger: VirtualCharger, ready: Callable[[], bool]) -> None:
        event = asyncio.Event()
        self._waiting[charger.id].append(event)
        try:
            while not ready():
                event.clear()
                await event.wait()
        finally:
            self._waiting[charger.id].remove(event)

    # --- Running ---

    async def run(self, chargers: Mapping[str, VirtualCharger]) -> None:
        """Inject every fault at its time. Returns once all are injected, unless one goes on
        acting (keep_going): then it runs until cancelled, with the fleet."""
        async with asyncio.TaskGroup() as tasks:
            for placed in self.placed:
                tasks.create_task(self._inject(placed, chargers[placed.entry.charger]))

    def _book(self, fault: Fault, due: datetime) -> None:
        windows = fault.plan(due)
        if windows and self._maintenance is None:
            raise ValueError(f"{fault.spec.id} books maintenance: the engine needs the schedule")
        for window in windows:
            assert self._maintenance is not None
            self._maintenance.book(window)
        held_from = fault.registration_held_from(due)
        if held_from is not None:
            if self._registrations is None:
                raise ValueError(f"{fault.spec.id} holds a registration: the engine needs them")
            self._registrations.hold(fault.charger_id, held_from)

    async def _inject(self, placed: Placed, charger: VirtualCharger) -> None:
        """`at` seconds after the charger's first accepted boot, never before it: before its
        first boot a charger is not in service yet, and a fault on it means nothing (a boot
        would even re-impose a heartbeat interval)."""
        fault = placed.fault
        await self.until(charger, lambda: charger.id in self.first_boot)
        placed.first_boot_at = self.first_boot[charger.id]
        self._book(fault, placed.first_boot_at + timedelta(seconds=placed.entry.at))
        since_boot = (self._now() - placed.first_boot_at).total_seconds()
        if placed.entry.at > since_boot:
            await self.sleep(placed.entry.at - since_boot)
        await self.until(charger, lambda: fault.ready(charger))
        # No await between the readiness check and the injection's first (synchronous) step:
        # nothing can change the charger in between.
        injected_at = self._now()
        self.injecting += 1
        try:
            await fault.inject(charger)
        except (TimeoutError, OCPPError):
            # Only the StatusNotification failed: set_status() stores the new status before
            # reporting it, so the fault is in place, and the next boot reports it.
            pass
        except InjectionFailedError as error:
            logger.warning("%s on %s not injected: %s", fault.spec.id, charger.id, error)
            return
        finally:
            self.injecting -= 1
        placed.injected_at = injected_at
        if not fault.latent:
            fault.symptom_at = injected_at  # there is something to see from now on
        await fault.keep_going(charger, self)
