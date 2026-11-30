"""The fault engine: injects a scenario's faults into running virtual chargers.

It acts on a charger only through its public methods and its hooks (charger/hooks.py): the
charger has no fault logic of its own. What it injected, when and how is ground truth: it
stays here and in the result file, never in the CSMS registry or the JSONL log.
"""

import asyncio
import hashlib
import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from ocpp.exceptions import OCPPError

from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.clock import Clock, Sleep
from ocpp_ops.faults.catalog import FAULTS, Fault
from ocpp_ops.faults.scenario import FaultEntry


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
    # By the engine's clock. Can be later than `at`: a fault may wait until it can be
    # injected (B1 waits for its connector to be free). None: not injected (yet).
    injected_at: datetime | None = None


class FaultEngine:
    """Implements ChargerHooks for every charger it is given to."""

    def __init__(self, entries: Sequence[FaultEntry], seed: int, now: Clock, sleep: Sleep) -> None:
        self.placed = [
            Placed(
                entry,
                FAULTS[entry.fault](
                    entry.charger,
                    entry.connector,
                    entry.params,
                    random.Random(fault_seed(seed, entry)),
                ),
            )
            for entry in entries
        ]
        self._now = now
        self._sleep = sleep
        # Events of injections waiting for a charger to be ready, set at each status change.
        self._waiting: dict[str, set[asyncio.Event]] = defaultdict(set)
        # For virtual-time runs: an engine is settled when no fault is sleeping until its
        # time and none is in the middle of an injection.
        self.timers = 0
        self.injecting = 0

    @property
    def quiet_chargers(self) -> frozenset[str]:
        """Chargers that must get no drivers (no-fault "quiet charger")."""
        return frozenset(p.entry.charger for p in self.placed if p.fault.quiet)

    # --- ChargerHooks ---

    def status_changed(self, charger: VirtualCharger, connector_id: int) -> None:
        for event in self._waiting.get(charger.id, ()):
            event.set()

    async def after_reboot(self, charger: VirtualCharger) -> None:
        for placed in self.placed:
            if placed.entry.charger == charger.id and placed.injected_at is not None:
                await placed.fault.after_reboot(charger)

    # --- Running ---

    async def run(self, chargers: Mapping[str, VirtualCharger]) -> None:
        """Inject every fault at its time, then return. `at` counts from this call."""
        async with asyncio.TaskGroup() as tasks:
            for placed in self.placed:
                tasks.create_task(self._inject(placed, chargers[placed.entry.charger]))

    async def _inject(self, placed: Placed, charger: VirtualCharger) -> None:
        if placed.entry.at > 0:
            self.timers += 1
            try:
                await self._sleep(placed.entry.at)
            finally:
                self.timers -= 1
        await self._until_ready(placed.fault, charger)
        # No await between the readiness check and the injection's first (synchronous) step:
        # nothing can change the charger in between.
        injected_at = self._now()
        self.injecting += 1
        try:
            await placed.fault.inject(charger)
        except (TimeoutError, OCPPError):
            # Only the StatusNotification failed: set_status() stores the new status before
            # reporting it, so the fault is in place, and the next boot reports it.
            pass
        finally:
            self.injecting -= 1
        placed.injected_at = injected_at

    async def _until_ready(self, fault: Fault, charger: VirtualCharger) -> None:
        event = asyncio.Event()
        self._waiting[charger.id].add(event)
        try:
            while not fault.ready(charger):
                event.clear()
                await event.wait()
        finally:
            self._waiting[charger.id].discard(event)
