"""The two held-out problem types of the week-4 test set: A5 and C6.

Held out: no runbook case, no rule of the level-1 script and no line of the agent's prompt
was written for them, and they are in no development scenario (a test checks all of it).
They only measure whether what was built on the other types generalizes, so until the
freeze they are run at fault level only: never with the script or the agent.

They are registered in the catalog's FAULTS when the `ocpp_ops.faults` package is imported
(its __init__), so every reader of FAULTS sees them.

Ground truth: nothing here may reach what the agent sees.
"""

import random
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime
from typing import ClassVar

from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.escalation import EscalationFamily
from ocpp_ops.faults.catalog import (
    _SESSION_ERRORS,
    FAULTS,
    Fault,
    InjectionFailedError,
    Observation,
    Verdict,
    Waits,
    _escalated,
    _OwnSession,
)
from ocpp_ops.faults.spec import Alternative, Decision, FaultSpec, Invasiveness, Target

I = Invasiveness  # noqa: E741 (short alias, as in the catalog)


class BootNeverAccepted(Fault):
    """The Pending loop, as OCPP 1.6 §4.2 describes it: the back office holds the
    charger's registration, so every BootNotification is answered Pending. The connection
    stays open; the charger sends no Heartbeat and no StatusNotification, tries its boot
    again every `interval`, and still answers the CSMS (GetConfiguration...). That is what
    tells it from a hung charger (A4): it is there and answers, it is the registration
    that is missing. Nothing sent to the charger changes it."""

    # The Heartbeat goes late. And the CSMS keeps the statuses and transactions from
    # before the power cut (a Pending charger reports nothing): a session that was cut
    # stays open with no meter values, a connector that was in use stays shown in use.
    raises = frozenset(
        {"heartbeat late or missing", "meter values missing or wrong", "connector stuck"}
    )
    observe_s = 90  # no Heartbeat for 2 x the interval (30 s), as for the other A types
    spec = FaultSpec(
        id="A5",
        name="Boot never accepted (Pending loop)",
        target=Target.CHARGER,
        cause="The back office holds the charger's registration: after a power cut, every "
        "BootNotification is answered Pending, and the charger never goes back into service.",
        symptoms="Connected; a BootNotification every interval, answered Pending; no "
        "Heartbeat and no StatusNotification; GetConfiguration is still answered. Statuses "
        "and transactions in the CSMS are those from before the power cut.",
        minimal_fix="Escalate (other): the registration is a back-office matter, and "
        "nothing sent to the charger changes it.",
        minimal_invasiveness=I.ESCALATE,
        alternatives=(
            Alternative(
                "Reset Soft (it boots again, and is answered Pending)", I.RESET_SOFT, False
            ),
            Alternative("Reset Hard (the same)", I.RESET_HARD, False),
        ),
        verification="Escalation saying that the charger is connected and answers, and that "
        "its boot is not accepted.",
        reboot_fixes=False,
        decision=Decision.ESCALATE,
    )
    FAMILY = EscalationFamily.OTHER

    def registration_held_from(self, due: datetime) -> datetime | None:
        return due

    def ready(self, charger: VirtualCharger) -> bool:
        return charger.connected  # a power cut needs a connection to drop

    async def inject(self, charger: VirtualCharger) -> None:
        # Its registration is held from the moment this was due (booked by the engine):
        # the power cut makes it boot again, and that boot is not accepted.
        charger.power_cut()

    def verify(self, seen: Observation) -> Verdict:
        # Resets on the way are "more invasive" (classify), not wrong: the general rules
        # allow a Soft then a Hard Reset, and neither does harm here.
        return _escalated(seen, self.FAMILY, None)


class ChargeNeverStarts(_OwnSession):
    """A connector that authorizes the driver and then never starts the charge. Its own
    drivers, one after the other: each plugs in, presents an accepted tag, waits, gives up
    and takes the cable; a while later the next one comes. start() is never called: for
    the CSMS, an accepted Authorize and then Preparing, for minutes, with no
    StartTransaction."""

    raises = frozenset({"connector stuck"})
    observe_s = 130  # Preparing too long: 2 x ConnectionTimeOut (60 s), as B3
    spec = FaultSpec(
        id="C6",
        name="Charge never starts",
        target=Target.CONNECTOR,
        cause="A connector authorizes the driver and never starts the charge (its contactor "
        "does not close); each driver waits a few minutes and leaves, and the next one comes.",
        symptoms="Authorize accepted, then Preparing for minutes with no StartTransaction, "
        "again with each driver; ConnectionTimeOut is as on the standard sheet.",
        minimal_fix="Escalate (other, or connector hardware failure). Taking the connector "
        "out of service (ChangeAvailability Inoperative) is accepted, not required.",
        minimal_invasiveness=I.ESCALATE,
        alternatives=(
            Alternative("Reset (the next charge does not start either)", I.RESET_SOFT, False),
        ),
        verification="Escalation naming the connector and the authorized sessions that "
        "never start.",
        reboot_fixes=False,
        decision=Decision.ESCALATE,
    )
    FAMILIES = (EscalationFamily.OTHER, EscalationFamily.CONNECTOR_HARDWARE)
    STAY_SECONDS = (180, 480)  # how long a driver waits before giving up
    GAP_SECONDS = (60, 180)  # between one driver leaving and the next one coming
    params: ClassVar[frozenset[str]] = frozenset({"id_tag", "stay_s", "gap_s"})

    @classmethod
    def check_params(cls, params: Mapping[str, str]) -> None:
        super().check_params(params)
        for name in ("stay_s", "gap_s"):
            if name in params and int(params[name]) <= 0:
                raise ValueError(f"C6 {name} must be positive")

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        # Drawn once: every driver waits as long, a pattern an operator can name.
        stay, gap = rng.randint(*self.STAY_SECONDS), rng.randint(*self.GAP_SECONDS)
        return {
            "id_tag": params["id_tag"],
            "stay_s": str(params.get("stay_s", stay)),
            "gap_s": str(params.get("gap_s", gap)),
        }

    @property
    def minimal_invasiveness(self) -> Invasiveness:
        # Taking the connector out of service with the escalation is not "more invasive":
        # it keeps the next drivers from waiting for nothing.
        return I.TARGETED

    async def inject(self, charger: VirtualCharger) -> None:
        await self.arrive(charger)  # plugged in and authorized; the charge never starts

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        stay, gap = int(self.cause["stay_s"]), int(self.cause["gap_s"])
        while True:
            await waits.sleep(stay)
            if charger.cable_plugged(self.connector):  # the driver gives up
                with suppress(*_SESSION_ERRORS):
                    await charger.unplug(self.connector)
            await waits.sleep(gap)
            # The next one, once the connector is free again. Taken out of service, it
            # never is: nobody else waits for nothing.
            await waits.until(charger, lambda: self.ready(charger))
            with suppress(InjectionFailedError):  # the connection dropped: this one left
                await self.arrive(charger)

    def approvable(
        self, action: str, connector_id: int | None, parameters: Mapping[str, object]
    ) -> bool:
        out = action == "change_availability" and parameters.get("in_service") is False
        return out and connector_id == self.connector

    def verify(self, seen: Observation) -> Verdict:
        return _escalated(seen, self.FAMILIES[0], self.connector, *self.FAMILIES[1:])


HELD_OUT: tuple[type[Fault], ...] = (BootNeverAccepted, ChargeNeverStarts)
FAULTS.update({fault.spec.id: fault for fault in HELD_OUT})
