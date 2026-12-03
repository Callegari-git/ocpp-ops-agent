"""Build the virtual chargers of a fleet file and run them all in one asyncio process."""

import asyncio
import hashlib
import random
from collections.abc import Collection
from dataclasses import dataclass

from ocpp_ops.charger.charger import KEEPALIVE_PING_SECONDS, VirtualCharger
from ocpp_ops.charger.hooks import ChargerHooks
from ocpp_ops.clock import Clock, Sleep
from ocpp_ops.fleet.config import Fleet
from ocpp_ops.fleet.usage import Driver, TagPool, usage_seed
from ocpp_ops.message_log import MessageLog


@dataclass(frozen=True)
class FleetMember:
    charger: VirtualCharger
    # Seconds to wait before the first connection, so the fleet doesn't connect all at once.
    startup_delay: float
    # One per connector when the fleet file has a `usage` section, otherwise none.
    drivers: tuple[Driver, ...] = ()


def charger_seed(fleet_seed: int, charger_id: str) -> int:
    """The seed of one charger's RNG, from the fleet seed and the charger's id.

    One RNG per charger, not one shared by the fleet: with a shared RNG, adding or removing
    a charger would shift the numbers every other charger draws. sha256 (not Python's
    hash(), which changes per process) makes it stable across runs and machines.
    """
    digest = hashlib.sha256(f"{fleet_seed}/{charger_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def build_fleet(
    fleet: Fleet,
    csms_url: str,
    *,
    now: Clock,
    sleep: Sleep,
    log: MessageLog | None = None,
    tags: TagPool | None = None,
    hooks: ChargerHooks | None = None,
    only: Collection[str] | None = None,
    quiet: Collection[str] = (),
    reserved: Collection[tuple[str, int]] = (),
    call_timeout: float = 30.0,
    ping_interval: float | None = KEEPALIVE_PING_SECONDS,
) -> list[FleetMember]:
    """The fleet's chargers, not started yet. `tags` is required when the fleet has usage:
    the idTags drivers present.

    For scenarios: `hooks` go to every charger (the fault engine), `only` keeps a subset of
    the chargers, `quiet` ones get no drivers, and neither does a `reserved` (charger id,
    connector) pair. Each charger's RNG depends only on the seed and its id, and each
    driver's on its connector too, so none of these changes the others' runs.
    `call_timeout`: how long a charger waits for each answer, on the injected clock.
    `ping_interval`: each charger's WebSocket keepalive, in real seconds (None: no pings,
    for runs on virtual time).
    """
    if fleet.usage is not None and tags is None:
        raise ValueError("a fleet with usage needs the tags drivers present")
    members = []
    for spec in fleet.chargers():
        if only is not None and spec.id not in only:
            continue
        rng = random.Random(charger_seed(fleet.seed, spec.id))
        # The first draw of the charger's own RNG, so the delay depends only on the fleet
        # seed and the charger id.
        startup_delay = rng.uniform(0, fleet.startup_jitter_seconds)
        charger = VirtualCharger(
            spec.id,
            csms_url,
            spec.connectors,
            now=now,
            sleep=sleep,
            rng=rng,
            vendor=spec.vendor,
            model=spec.model,
            log=log,
            max_power_w=spec.max_power_w,
            plugged_status_after_reboot=spec.plugged_status_after_reboot,
            initial_config=fleet.charger_config,
            hooks=hooks,
            call_timeout=call_timeout,
            ping_interval=ping_interval,
        )
        drivers: tuple[Driver, ...] = ()
        if fleet.usage is not None and tags is not None and spec.id not in quiet:
            drivers = tuple(
                Driver(
                    charger,
                    connector_id,
                    fleet.usage,
                    tags,
                    random.Random(usage_seed(fleet.seed, spec.id, connector_id)),
                )
                for connector_id in range(1, spec.connectors + 1)
                if (spec.id, connector_id) not in reserved
            )
        members.append(FleetMember(charger, startup_delay, drivers))
    return members


async def run_fleet(members: list[FleetMember], sleep: Sleep) -> None:
    """Run every charger until cancelled.

    Network failures are handled inside each charger (it reconnects). Anything else that
    escapes a charger is a bug: the TaskGroup then stops the whole fleet, loudly.
    """
    async with asyncio.TaskGroup() as tasks:
        for member in members:
            tasks.create_task(run_member(member, sleep), name=member.charger.id)


async def run_member(member: FleetMember, sleep: Sleep) -> None:
    """One charger of the fleet, until cancelled: its start-up delay, then the charger and
    its drivers. Drivers only act once the charger has booted, so they start together
    with it."""
    await sleep(member.startup_delay)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(member.charger.run())
        for driver in member.drivers:
            tasks.create_task(driver.run(sleep))
