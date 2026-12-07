"""The faults the engine can inject, from docs/faults/catalog.md (the spec for each one).

Each fault is a small class: its spec, what it does to the charger (only through the
charger's public methods and hooks), and how to tell whether it is resolved.

Ground truth: nothing here may reach what the agent sees.
"""

import asyncio
import random
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import ClassVar, Protocol

from ocpp.exceptions import OCPPError
from ocpp.v16.enums import AuthorizationStatus, AvailabilityType, ConfigurationStatus, Measurand
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S
from websockets.exceptions import ConnectionClosed

from ocpp_ops.charger.charger import LockCondition, SessionError, VirtualCharger
from ocpp_ops.charger.state_machine import IN_USE
from ocpp_ops.charger.transactions import ChargerTransaction
from ocpp_ops.clock import Clock
from ocpp_ops.csms.escalation import Escalation, EscalationFamily
from ocpp_ops.csms.maintenance import MaintenanceWindow
from ocpp_ops.csms.registry import ChargerState, Transaction, energy_register_wh
from ocpp_ops.faults.spec import Action, Alternative, Decision, FaultSpec, Invasiveness, Target
from ocpp_ops.message_log import Direction, Frame

I = Invasiveness  # noqa: E741 (short alias for the specs below)


@dataclass(frozen=True)
class Observation:
    """What a verification looks at: the evaluator's view, which may read the charger
    itself (the agent never can)."""

    charger: VirtualCharger
    csms: ChargerState | None  # the CSMS registry's view; None if never connected
    standard: Mapping[str, str]  # the standard config sheet of the charger's model
    now: datetime
    injected_at: datetime
    escalations: tuple[Escalation, ...] = ()  # of this charger, since the injection


@dataclass(frozen=True)
class Verdict:
    resolved: bool
    reason: str


class InjectionFailedError(Exception):
    """The fault could not be put in place (e.g. the connection dropped half-way). The
    engine leaves it not injected."""


class Waits(Protocol):
    """What the engine offers a fault that goes on after its injection (keep_going)."""

    async def sleep(self, seconds: float) -> None: ...

    async def until(self, charger: VirtualCharger, ready: Callable[[], bool]) -> None:
        """Return once `ready()` is true, checked again at every status change."""


@contextmanager
def report_may_fail() -> Iterator[None]:
    """For status changes made by a fault. set_status() stores the new status before
    reporting it: if only the report fails, the change is made, and the next boot reports
    it."""
    with suppress(TimeoutError, OCPPError):
        yield


class Fault(ABC):
    """One fault placed on one charger (or connector) by a scenario."""

    spec: ClassVar[FaultSpec]
    # Scenario `params` this fault accepts, and those it cannot do without.
    params: ClassVar[frozenset[str]] = frozenset()
    required_params: ClassVar[frozenset[str]] = frozenset()
    # No drivers on this charger (no-fault "quiet charger").
    quiet: ClassVar[bool] = False
    # A latent fault shows later than its injection, when its session (or its maintenance
    # window) reaches some point: it says so itself, with shown(). Any other shows from
    # its injection on, and the engine sets `symptom_at` then.
    latent: ClassVar[bool] = False
    # How long after its symptom shows monitoring has, at the latest, opened an incident
    # for it, in seconds: the detector's threshold for that symptom, with RB-00's values
    # and the default fleet's settings (Heartbeat every 30 s, a meter sample every 10 s,
    # ConnectionTimeOut 60 s), plus a margin. None: a normal situation that crosses no
    # threshold, so nothing is opened. A run must last at least this long after the
    # symptom, or whoever watched had no chance (the scenario generator sees to it; a
    # test checks the values on an untouched run).
    observe_s: ClassVar[float | None] = None
    # The symptom families monitoring may raise for it (the runbooks' own words, as the
    # incident log has them; a test checks them on an untouched run). Two problems that
    # raise the same family on one charger could not be told apart: a scenario never
    # places them together.
    raises: ClassVar[frozenset[str]] = frozenset()
    # It plays a driver's session on its connector (so a charger-wide problem with meter
    # values would show there too, and be taken for its own).
    plays_a_session: ClassVar[bool] = False

    def __init__(
        self,
        charger_id: str,
        connector_id: int | None,
        params: Mapping[str, str],
        rng: random.Random,
        now: Clock,
    ) -> None:
        self.check_params(params)
        self.charger_id = charger_id
        self.connector_id = connector_id
        self._now = now  # the run's clock
        # When an operator first had something to see; None: not yet.
        self.symptom_at: datetime | None = None
        # The actual cause, recorded in the ground truth (e.g. the wrong value used).
        self.cause: dict[str, str] = self.draw_cause(params, rng)

    @classmethod
    def check_params(cls, params: Mapping[str, str]) -> None:
        unknown = set(params) - cls.params
        if unknown:
            raise ValueError(f"{cls.spec.id} takes no parameter {', '.join(sorted(unknown))}")
        missing = cls.required_params - set(params)
        if missing:
            raise ValueError(f"{cls.spec.id} needs the parameter {', '.join(sorted(missing))}")

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        return {}

    @property
    def decision(self) -> Decision:
        """The expected decision for this placed fault. Faults with variants (A4, B4) say
        which branch of their spec's decision applies."""
        return self.spec.decision

    @property
    def minimal_invasiveness(self) -> Invasiveness:
        """The most invasive step of the expected path for this placed fault: actions up to
        it score "minimal fix". Faults with variants say which path applies (A4, B4: the
        runbook's next step when the first one has no effect is expected, not too much)."""
        return self.spec.minimal_invasiveness

    def plan(self, due: datetime) -> list[MaintenanceWindow]:
        """Maintenance an operator booked ahead for this fault's target, once the time it is
        due is known (at its charger's first boot). Agent-visible: neutral notes only."""
        return []

    def registration_held_from(self, due: datetime) -> datetime | None:
        """From when the back office holds this fault's charger as not accepted (its
        BootNotifications are then answered Pending), once the time the fault is due is
        known. By default never."""
        return None

    def ready(self, charger: VirtualCharger) -> bool:
        """Can it be injected now? The engine waits until it can."""
        return True

    async def inject(self, charger: VirtualCharger) -> None:  # noqa: B027 (optional)
        """Do it. No-fault scenarios do nothing."""

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:  # noqa: B027
        """After the injection, for faults that go on acting (flapping, an EV that stops
        drawing power later). By default nothing."""

    async def after_reboot(self, charger: VirtualCharger) -> None:  # noqa: B027 (optional)
        """What a reboot does to it (after injection only). By default it survives."""

    def boot_interval(self, charger: VirtualCharger, offered: int | None) -> int | None:
        """The heartbeat interval the firmware adopts at boot (after injection only). By
        default the one offered by the CSMS (charger/hooks.py)."""
        return offered

    async def frame(self, charger: VirtualCharger, direction: Direction, frame: Frame) -> bool:
        """A frame of the charger (after injection only): True lets it through, False drops
        it, waiting holds it (charger/frames.py). By default everything goes through."""
        return True

    @property
    def symptom_shown(self) -> bool:
        """Has an operator had anything to see yet? Most faults show from their injection
        on. A latent one says no until its symptom is there, and is scored "no symptom
        yet" instead of "not resolved" (evaluate.py)."""
        return self.symptom_at is not None

    def shown(self) -> None:
        """For a latent fault: its symptom is there from now on."""
        if self.symptom_at is None:
            self.symptom_at = self._now()

    @abstractmethod
    def verify(self, seen: Observation) -> Verdict: ...

    def wrong_actions(self, actions: Sequence[Action]) -> list[str]:
        """Actions this fault makes wrong, besides the one that is wrong for every fault (a
        Reset that interrupts a transaction, see evaluate.py)."""
        return []

    def untried(self, actions: Sequence[Action]) -> list[str]:
        """Where the expected decision is "try the fix, escalate if it does not work": the
        steps of that path that were not sent before the escalation. Escalating without
        them is not a justified escalation: nobody could know yet that the fix would not
        work. By default none (a fault with one fix, or one that is only escalated)."""
        return []

    def tolerates(self, action: Action) -> bool:
        """For a normal situation, where any action is a false positive: is this one the
        exception its runbook allows? By default there is none."""
        return False

    def told(self, at: datetime) -> bool:
        """Could an operator have told, at `at`, that the problem was still there? A
        "resolved" closure is a wrong conclusion only if so. By default yes: once the
        symptom shows, it says what it is. A2 says no until a boot has shown the
        firmware's value back (before it, it is A1 to anybody)."""
        return True

    def approvable(
        self, action: str, connector_id: int | None, parameters: Mapping[str, object]
    ) -> bool:
        """Would a human who knows the cause approve this request? Only the actions that
        need an approval and are on this fault's expected path (its runbook's): a Reset, an
        availability change, closing a transaction in the CSMS. By default none.
        `action` and `parameters` as in an approval request (agent/approval.py)."""
        return False

    @property
    def connector(self) -> int:
        if self.connector_id is None:
            raise ValueError(f"{self.spec.id} needs a connector")
        return self.connector_id


def _set_config(charger: VirtualCharger, key: str, value: str) -> None:
    """As a ChangeConfiguration would, so it takes effect at once (heartbeat, sampling)."""
    if charger.change_configuration(key, value) != ConfigurationStatus.accepted:
        raise ValueError(f"{charger.id} refused {key}={value}")


def _config_mismatch(key: str, actual: int, seen: Observation) -> Verdict | None:
    expected = int(seen.standard[key])
    if actual == expected:
        return None
    return Verdict(False, f"{key} is {actual}, the standard sheet says {expected}")


def _heartbeats_arrive(seen: Observation) -> Verdict:
    """HeartbeatInterval as on the sheet, and a Heartbeat within 2 × that interval."""
    actual = seen.charger.config.heartbeat_interval
    if mismatch := _config_mismatch("HeartbeatInterval", actual, seen):
        return mismatch
    last = seen.csms.last_heartbeat if seen.csms else None
    if last is None or last <= seen.injected_at:
        return Verdict(False, "no Heartbeat received since the problem started")
    silence = (seen.now - last).total_seconds()
    if silence > 2 * actual:
        return Verdict(False, f"last Heartbeat {silence:.0f} s ago, expected every {actual} s")
    return Verdict(True, f"HeartbeatInterval is {actual} and Heartbeats arrive")


def _watched_transactions(seen: Observation, interval: int) -> list[Transaction]:
    """Active transactions old enough to expect a sample: started more than 2 × the sample
    interval ago. None if sampling is off."""
    if interval == 0 or seen.csms is None:
        return []
    return [
        t
        for t in seen.csms.active_transactions.values()
        if (seen.now - t.started_at).total_seconds() > 2 * interval
    ]


def _no_recent_sample(seen: Observation, transaction: Transaction, interval: int) -> bool:
    reading = transaction.last_meter_value
    return reading is None or (seen.now - reading.timestamp).total_seconds() > 2 * interval


def _escalated(
    seen: Observation, family: EscalationFamily, connector_id: int | None, *also: EscalationFamily
) -> Verdict:
    """An escalation of the right family (`also`: other families that are right too). For
    a connector fault, one about that connector or about the whole charger (no connector,
    or 0)."""
    accepted = (family, *also)
    here = [
        e
        for e in seen.escalations
        if connector_id is None or e.connector_id in (None, 0, connector_id)
    ]
    if not here:
        return Verdict(False, "not escalated")
    right = [e.family for e in here if e.family in accepted]
    if right:
        return Verdict(True, f"escalated as {right[0]}")
    return Verdict(False, f"escalated as {here[-1].family}, expected {' or '.join(accepted)}")


def _connector_status(seen: Observation, connector_id: int) -> S | None:
    connector = seen.csms.connectors.get(connector_id) if seen.csms else None
    return connector.status if connector else None


def _reconciled(seen: Observation, transaction_id: int) -> Verdict:
    """The CSMS closed this transaction itself (CentralSystem.reconcile_transaction)."""
    history = seen.csms.finished_transactions if seen.csms else []
    finished = [t for t in history if t.id == transaction_id]
    if not finished:
        return Verdict(False, f"transaction {transaction_id} still active")
    if finished[-1].reconciled is None:
        return Verdict(False, f"transaction {transaction_id} closed, but not reconciled")
    return Verdict(True, f"transaction {transaction_id} reconciled (estimated end)")


def _other_reconciliations(actions: Sequence[Action], transaction_id: int | None) -> list[str]:
    """Closing a transaction that was not the orphan: real data thrown away."""
    return [
        f"{a.description}: not the orphan transaction"
        for a in actions
        if a.command == "Reconciliation" and a.payload["transactionId"] != transaction_id
    ]


_SESSION_ERRORS = (SessionError, ConnectionClosed, TimeoutError, OCPPError)
# Neutral: the schedule is on what the agent sees (no fault id, no spec text).
MAINTENANCE_NOTE = "maintenance visit"


def _maintenance(fault: "Fault", start: datetime, minutes: int) -> MaintenanceWindow:
    return MaintenanceWindow(
        charger_id=fault.charger_id,
        connector_id=fault.connector_id,
        start=start,
        end=start + timedelta(minutes=minutes),
        note=MAINTENANCE_NOTE,
    )


class _OwnSession(Fault):
    """A fault (or no-fault scenario) that needs a session and plays its driver itself, with
    an accepted tag (`id_tag`): what it shows never depends on a random driver turning up.
    The engine reserves the connector of every connector-level fault (no usage driver on
    it), so the connector is free when the fault is due."""

    params: ClassVar[frozenset[str]] = frozenset({"id_tag"})
    required_params: ClassVar[frozenset[str]] = frozenset({"id_tag"})
    plays_a_session = True

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        return {"id_tag": params["id_tag"]}

    def ready(self, charger: VirtualCharger) -> bool:
        return charger.booted and charger.connector(self.connector).status == S.available

    async def arrive(self, charger: VirtualCharger) -> None:
        """The driver plugs in and presents the tag (Available -> Preparing, authorized)."""
        await self._or_leave(charger, self._arrive(charger))

    async def start_session(self, charger: VirtualCharger) -> None:
        """arrive(), then the transaction starts (-> Charging)."""
        await self._or_leave(charger, self._start(charger))

    async def end_session(self, charger: VirtualCharger) -> None:
        """The driver stops the transaction, if it is still running (a Reset may have ended
        it), and takes the cable. Whatever fails, the charger's state stays consistent."""
        connector_id = self.connector
        if charger.transaction(connector_id) is not None:
            with suppress(*_SESSION_ERRORS):
                await charger.stop(connector_id)
        if charger.cable_plugged(connector_id):
            with suppress(*_SESSION_ERRORS):
                await charger.unplug(connector_id)

    async def _arrive(self, charger: VirtualCharger) -> None:
        connector_id, tag = self.connector, self.cause["id_tag"]
        await charger.plug_in(connector_id)
        status = await charger.authorize(connector_id, tag)
        if status != AuthorizationStatus.accepted:
            raise ValueError(f"{self.spec.id}: id_tag {tag} is {status}, not Accepted")

    async def _start(self, charger: VirtualCharger) -> None:
        await self._arrive(charger)
        await charger.start(self.connector)

    async def _or_leave(self, charger: VirtualCharger, steps: Awaitable[None]) -> None:
        try:
            await steps
        except _SESSION_ERRORS as error:
            # The connection dropped half-way: like a driver, take the cable and go.
            if charger.connector(self.connector).status in IN_USE:
                with suppress(*_SESSION_ERRORS):
                    await charger.unplug(self.connector)
            raise InjectionFailedError(repr(error)) from error


def _resets(actions: Sequence[Action]) -> list[Action]:
    return [a for a in actions if a.command == "Reset"]


def _too_many_resets(actions: Sequence[Action], allowed: int) -> list[str]:
    count = len(_resets(actions))
    if count <= allowed:
        return []
    return [f"{count} Resets (more than {allowed})" if allowed else f"{count} Reset(s)"]


def _reset_types(actions: Sequence[Action]) -> list[str]:
    return [str(a.payload["type"]) for a in _resets(actions)]


# RB-03: a cable left plugged in for more than this is escalated as *other*, so that
# someone can contact the driver or the site. That escalation is the runbook's own.
CABLE_LEFT_FOR = timedelta(hours=1)


def _cable_left_escalation(action: Action, connector_id: int, since: datetime | None) -> bool:
    """Is this the escalation RB-03 asks for: *other*, about this connector (or its
    charger), more than an hour after the cable was left (`since`)?"""
    if action.command != "Escalation" or since is None:
        return False
    about_it = action.payload["connectorId"] in (None, 0, connector_id)
    other = action.payload["family"] == EscalationFamily.OTHER
    return about_it and other and action.at - since > CABLE_LEFT_FOR


def _untried_before_escalating(
    actions: Sequence[Action],
    family: EscalationFamily,
    connector_id: int | None,
    steps: Sequence[str],
) -> list[str]:
    """Which of `steps` (action descriptions, e.g. "Reset Soft") were not sent before the
    first escalation of `family` about this connector or the whole charger. Before, in
    the order of the CSMS log: two actions can carry the same time. No such escalation:
    nothing to say, the fault is simply not resolved."""
    for position, action in enumerate(actions):
        about = action.payload.get("connectorId")
        here = connector_id is None or about in (None, 0, connector_id)
        if action.command == "Escalation" and action.payload["family"] == family and here:
            sent = {earlier.description for earlier in actions[:position]}
            return [step for step in steps if step not in sent]
    return []


def _resets_out_of_order(actions: Sequence[Action]) -> list[str]:
    """Where resets are the expected path (a hung charger): at most one Soft and one Hard,
    and a Hard only after a Soft."""
    types = _reset_types(actions)
    wrong = []
    if types.count("Soft") > 1 or types.count("Hard") > 1:
        wrong.append(f"{len(types)} Resets (more than one Soft and one Hard)")
    if "Hard" in types and "Soft" not in types[: types.index("Hard")]:
        wrong.append("Reset Hard without a Reset Soft first")
    return wrong


# --- A. Communication ----------------------------------------------------------------------


class WrongHeartbeatInterval(Fault):
    raises = frozenset({"heartbeat late or missing"})
    observe_s = 90  # Heartbeat late: 2 x 30 s after the last one
    spec = FaultSpec(
        id="A1",
        name="Wrong HeartbeatInterval",
        target=Target.CHARGER,
        cause="HeartbeatInterval set to 0 or a very large value on the charger.",
        symptoms="Charger connected and booted, no Heartbeat for longer than 2 × the expected "
        "interval; other messages may still arrive.",
        minimal_fix="ChangeConfiguration HeartbeatInterval to the expected value.",
        minimal_invasiveness=I.TARGETED,
        alternatives=(
            Alternative(
                "Reset Soft (the CSMS re-imposes the interval at boot)", I.RESET_SOFT, True
            ),
            Alternative("Reset Hard", I.RESET_HARD, True),
        ),
        verification="GetConfiguration shows the value, and Heartbeats arrive at that interval.",
        reboot_fixes=True,
        decision=Decision.FIX,
    )
    params = frozenset({"value"})
    # 0: heartbeats off. The others: far longer than any CSMS would ask for.
    WRONG_VALUES = ("0", "3600", "86400")

    @classmethod
    def check_params(cls, params: Mapping[str, str]) -> None:
        super().check_params(params)
        if not params.get("value", "0").isdigit():
            raise ValueError(f"{cls.spec.id} value: HeartbeatInterval is a whole number of seconds")

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        value = params["value"] if "value" in params else rng.choice(self.WRONG_VALUES)
        return {"HeartbeatInterval": value}

    async def inject(self, charger: VirtualCharger) -> None:
        _set_config(charger, "HeartbeatInterval", self.cause["HeartbeatInterval"])

    def verify(self, seen: Observation) -> Verdict:
        return _heartbeats_arrive(seen)


class IgnoresBootInterval(WrongHeartbeatInterval):
    """A1's cause and values, but the firmware brings it back at every boot."""

    spec = FaultSpec(
        id="A2",
        name="Firmware ignores the boot interval",
        target=Target.CHARGER,
        cause="The charger does not adopt the interval from BootNotification.conf: at every "
        "boot it falls back to a wrong HeartbeatInterval of its own.",
        symptoms="Same as A1, and it comes back after every reboot.",
        minimal_fix="ChangeConfiguration HeartbeatInterval (after each boot, until a firmware "
        "fix), and escalate: the firmware does not keep its configuration.",
        minimal_invasiveness=I.TARGETED,
        alternatives=(
            Alternative("Reset (the firmware falls back to its own value)", I.RESET_SOFT, False),
        ),
        verification="Heartbeats at the expected interval, and an escalation naming a "
        "firmware that does not keep its configuration.",
        reboot_fixes=False,
        decision=Decision.FIX_AND_ESCALATE,
        wrong_actions=("Repeated resets",),
    )
    FAMILY = EscalationFamily.FIRMWARE_CONFIGURATION
    params = frozenset({"value", "reboot_after_s"})
    # The charger reboots this long after each ChangeConfiguration of the key (drawn per
    # change from the fault's RNG, unless given), until a revert has shown: a boot after
    # the key was changed to another value, with the firmware's value back. So the first
    # fix is undone once, whatever the worker's speed. Not at a fixed time after the
    # injection: a worker who fixed after that reboot would never see it, and nothing
    # would tell A2 from A1. After the revert, no more reboots: the fix made then holds.
    REBOOT_AFTER_CHANGE_SECONDS = (300, 900)

    def __init__(
        self,
        charger_id: str,
        connector_id: int | None,
        params: Mapping[str, str],
        rng: random.Random,
        now: Clock,
    ) -> None:
        super().__init__(charger_id, connector_id, params, rng, now)
        self._rng = rng  # the delay of each reboot, drawn when its change comes
        self._changed = asyncio.Event()
        # The first revert: a boot after the key was changed to another value, with the
        # firmware's value back. A boot while the key still held the firmware's value shows
        # nothing (A1 looks the same). Before it, nothing an operator could see told A2
        # from A1.
        self.reverted_at: datetime | None = None

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        cause = super().draw_cause(params, rng)
        if "reboot_after_s" in params:
            cause["reboot_after_s"] = params["reboot_after_s"]
        return cause

    async def frame(self, charger: VirtualCharger, direction: Direction, frame: Frame) -> bool:
        """Notes each ChangeConfiguration of the key the charger receives: a reboot will
        follow it. Lets everything through."""
        if (direction, frame.message_type, frame.action) == ("in", "CALL", "ChangeConfiguration"):
            if isinstance(frame.payload, dict) and frame.payload.get("key") == "HeartbeatInterval":
                self._changed.set()
        return True

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        while self.reverted_at is None:
            await self._changed.wait()
            fixed = self.cause.get("reboot_after_s")
            await waits.sleep(
                int(fixed) if fixed else self._rng.randint(*self.REBOOT_AFTER_CHANGE_SECONDS)
            )
            await waits.until(charger, lambda: charger.booted)  # not in the middle of a reboot
            # Changes made meanwhile are followed by this reboot too.
            self._changed.clear()
            if self.reverted_at is None:  # a Reset after the fix may have shown it already
                charger.power_cut()

    def told(self, at: datetime) -> bool:
        """Could an operator have seen at `at` that this is not A1? Only once a revert has
        shown (reverted_at)."""
        return self.reverted_at is not None and self.reverted_at <= at

    def boot_interval(self, charger: VirtualCharger, offered: int | None) -> int | None:
        firmware = int(self.cause["HeartbeatInterval"])
        # Before it adopts anything: the value kept from before the boot. Another value
        # than the firmware's means somebody changed it; the firmware now puts its own back.
        if self.reverted_at is None and charger.config.heartbeat_interval != firmware:
            self.reverted_at = self._now()
        return firmware

    def verify(self, seen: Observation) -> Verdict:
        heartbeats = _heartbeats_arrive(seen)
        escalation = _escalated(seen, self.FAMILY, None)
        resolved = heartbeats.resolved and escalation.resolved
        return Verdict(resolved, f"{heartbeats.reason}; {escalation.reason}")

    def wrong_actions(self, actions: Sequence[Action]) -> list[str]:
        return _too_many_resets(actions, allowed=1)


class ZombieCharger(Fault):
    raises = frozenset({"heartbeat late or missing"})
    observe_s = 90  # Heartbeat late: 2 x 30 s after the last one
    spec = FaultSpec(
        id="A4",
        name="Zombie charger",
        target=Target.CHARGER,
        cause="The WebSocket stays open but the charger stops sending anything and stops "
        "answering CALLs.",
        symptoms="No Heartbeat, no StatusNotification, CSMS commands time out; no "
        "DISCONNECTED line.",
        minimal_fix="Reset Soft; if it has no effect, Reset Hard; if that has no effect "
        "either, escalate (charger unresponsive).",
        minimal_invasiveness=I.RESET_SOFT,
        alternatives=(Alternative("Reset Hard", I.RESET_HARD, True),),
        verification="New BootNotification and Heartbeats after the action, or escalation if none.",
        reboot_fixes=None,  # "Usually": the `recovers` variant
        decision=Decision.FIX_ELSE_ESCALATE,
    )
    params = frozenset({"recovers"})
    FAMILY = EscalationFamily.CHARGER_UNRESPONSIVE
    # No drivers: once frozen, a charger's screen does not respond and drivers go
    # elsewhere. (Before the injection too: a simplification, sessions play no part here.)
    quiet = True

    def __init__(
        self,
        charger_id: str,
        connector_id: int | None,
        params: Mapping[str, str],
        rng: random.Random,
        now: Clock,
    ) -> None:
        super().__init__(charger_id, connector_id, params, rng, now)
        self._hung = False
        self._woken = asyncio.Event()

    @classmethod
    def check_params(cls, params: Mapping[str, str]) -> None:
        super().check_params(params)
        if params.get("recovers", "yes") not in ("yes", "no"):
            raise ValueError("A4 recovers: yes or no")

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        # yes: a software hang that a Reset clears. no: the Reset is not heard either.
        return {"recovers": params.get("recovers") or rng.choice(("yes", "no"))}

    @property
    def recovers(self) -> bool:
        return self.cause["recovers"] == "yes"

    @property
    def decision(self) -> Decision:
        return Decision.FIX if self.recovers else Decision.ESCALATE

    @property
    def minimal_invasiveness(self) -> Invasiveness:
        # It does not recover: Soft, then Hard, then the escalation is the expected path.
        return I.RESET_SOFT if self.recovers else I.RESET_HARD

    def wrong_actions(self, actions: Sequence[Action]) -> list[str]:
        return _resets_out_of_order(actions)

    def untried(self, actions: Sequence[Action]) -> list[str]:
        """Does not recover: only a Soft then a Hard Reset without effect tell it from a
        hang that a Reset clears. The escalation comes after both."""
        if self.recovers:
            return []
        return _untried_before_escalating(actions, self.FAMILY, None, ["Reset Soft", "Reset Hard"])

    def approvable(
        self, action: str, connector_id: int | None, parameters: Mapping[str, object]
    ) -> bool:
        # Soft, then Hard if it had no effect: the guardrails keep that order.
        return action == "reset"

    async def inject(self, charger: VirtualCharger) -> None:
        self._hung = True

    async def frame(self, charger: VirtualCharger, direction: Direction, frame: Frame) -> bool:
        if not self._hung:
            return True
        if direction == "in":
            if self.recovers and (frame.message_type, frame.action) == ("CALL", "Reset"):
                # The reset path still works: the hang ends, held frames go out, it reboots.
                self._hung = False
                self._woken.set()
                return True
            return False  # nothing it receives is processed: commands time out
        # Nothing it sends leaves: held, not dropped, so its own CALLs never time out and
        # the socket stays open (charger/frames.py). Released if a Reset wakes it up: a
        # stale Heartbeat then crosses the Reset answer, which the CSMS must not lose
        # (CsmsChargePoint.start).
        await self._woken.wait()
        return True

    def verify(self, seen: Observation) -> Verdict:
        if not self.recovers:
            return _escalated(seen, self.FAMILY, None)
        boot = seen.csms.boot_time if seen.csms else None
        if boot is None or boot <= seen.injected_at:
            return Verdict(False, "no BootNotification since the charger went silent")
        heartbeat = seen.csms.last_heartbeat if seen.csms else None
        if heartbeat is None or heartbeat < boot:
            return Verdict(False, "rebooted, but no Heartbeat since")
        interval = int(seen.standard["HeartbeatInterval"])
        silence = (seen.now - heartbeat).total_seconds()
        if silence > 2 * interval:
            return Verdict(False, f"last Heartbeat {silence:.0f} s ago")
        return Verdict(True, "rebooted, and Heartbeats arrive")


# --- B. Connector state --------------------------------------------------------------------


class SoftwareFaulted(Fault):
    raises = frozenset({"connector faulted"})
    observe_s = 10  # any Faulted status: at the next look
    spec = FaultSpec(
        id="B1",
        name="Software Faulted (transient lock error)",
        target=Target.CONNECTOR,
        cause="A connector goes Faulted with errorCode ConnectorLockFailure, cleared by a reboot.",
        symptoms="StatusNotification Faulted + error code, connector unusable.",
        minimal_fix="Reset Soft when no transaction is active on the charger.",
        minimal_invasiveness=I.RESET_SOFT,
        alternatives=(
            Alternative("Reset Hard", I.RESET_HARD, True),
            Alternative("ChangeAvailability (the lock error stays)", I.TARGETED, False),
        ),
        verification="After reboot, the connector reports Available with NoError.",
        reboot_fixes=True,
        decision=Decision.FIX,
    )
    ERROR_CODE = E.connector_lock_failure

    def ready(self, charger: VirtualCharger) -> bool:
        # Only on a free connector: a transaction on a Faulted connector is not modeled yet.
        return charger.connector(self.connector).status == S.available

    async def inject(self, charger: VirtualCharger) -> None:
        await charger.set_status(self.connector, S.faulted, self.ERROR_CODE)

    async def after_reboot(self, charger: VirtualCharger) -> None:
        # A software lock error: the power-up self-test finds the lock working again.
        if charger.connector(self.connector).error_code == self.ERROR_CODE:
            await charger.clear_fault(self.connector)

    def approvable(
        self, action: str, connector_id: int | None, parameters: Mapping[str, object]
    ) -> bool:
        # A software state: a Soft Reset, then a Hard one if it is still Faulted.
        return action == "reset"

    def verify(self, seen: Observation) -> Verdict:
        connector = seen.csms.connectors.get(self.connector) if seen.csms else None
        if connector is None or connector.status is None:
            return Verdict(False, f"connector {self.connector}: no status known")
        if connector.status == S.faulted or seen.charger.connector(self.connector).status == (
            S.faulted
        ):
            return Verdict(False, f"connector {self.connector} still Faulted")
        if connector.error_code not in (None, E.no_error):
            return Verdict(False, f"connector {self.connector} reports {connector.error_code}")
        return Verdict(True, f"connector {self.connector} is {connector.status} with NoError")


class StuckInFinishing(_OwnSession):
    raises = frozenset({"connector stuck"})
    spec = FaultSpec(
        id="B4",
        name="Connector stuck in Finishing (lock stuck)",
        target=Target.CONNECTOR,
        cause="After a transaction, the connector lock does not release; status stays Finishing.",
        symptoms="Finishing with error code ConnectorLockFailure for a long time after "
        "StopTransaction, next driver cannot plug in.",
        minimal_fix="UnlockConnector.",
        minimal_invasiveness=I.TARGETED,
        alternatives=(
            Alternative(
                "Reset Soft (the power-up unlock frees a stuck lock, not a jammed one)",
                I.RESET_SOFT,
                False,
            ),
        ),
        verification="The connector goes Available, or escalation after UnlockFailed.",
        reboot_fixes=None,  # "Sometimes": the `unlock` variant
        decision=Decision.FIX_ELSE_ESCALATE,
    )
    params = frozenset({"id_tag", "unlock"})
    FAMILY = EscalationFamily.CONNECTOR_HARDWARE
    # Its own session lasts this long: the lock shows when it ends.
    STOP_AFTER_SECONDS = (20, 60)
    # The driver, stuck with the car, tries to remove the cable again this often.
    RETRY_SECONDS = 30
    latent = True  # nothing to see until its session has ended on the stuck lock
    observe_s = 310  # Finishing too long: 5 minutes after the transaction ended

    @classmethod
    def check_params(cls, params: Mapping[str, str]) -> None:
        super().check_params(params)
        if params.get("unlock", "works") not in ("works", "fails"):
            raise ValueError("B4 unlock: works or fails")

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        return {
            **super().draw_cause(params, rng),
            "unlock": params.get("unlock") or rng.choice(("works", "fails")),
            "stop_after_s": str(rng.randint(*self.STOP_AFTER_SECONDS)),
        }

    @property
    def unlock_works(self) -> bool:
        return self.cause["unlock"] == "works"

    @property
    def decision(self) -> Decision:
        return Decision.FIX if self.unlock_works else Decision.ESCALATE

    @property
    def minimal_invasiveness(self) -> Invasiveness:
        # Jammed: UnlockConnector (UnlockFailed), then a Soft Reset (its power-up unlock
        # frees a lock that is only stuck), then the escalation is the expected path.
        return I.TARGETED if self.unlock_works else I.RESET_SOFT

    async def inject(self, charger: VirtualCharger) -> None:
        # Its own session first; the lock (read when the transaction ends) only once that
        # has started, so a failed start leaves no broken lock behind.
        await self.start_session(charger)
        condition = LockCondition.STUCK if self.unlock_works else LockCondition.JAMMED
        charger.set_lock_condition(self.connector, condition)

    def _stuck(self, charger: VirtualCharger) -> bool:
        connector_id = self.connector
        return (
            charger.connector(connector_id).status == S.finishing
            and charger.cable_locked(connector_id)
            and charger.transaction(connector_id) is None
        )

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        """Plays the driver: stops the session after a while, then cannot leave, and tries
        to unplug every RETRY_SECONDS until the cable is free."""
        await waits.sleep(int(self.cause["stop_after_s"]))
        if charger.transaction(self.connector) is not None:
            with suppress(*_SESSION_ERRORS):
                await charger.stop(self.connector)
        # Stuck now, unless a Reset ended the session meanwhile and its power-up unlock
        # freed the lock: then nothing ever showed, and the driver just leaves.
        if self._stuck(charger):
            self.shown()
        while charger.cable_locked(self.connector):
            await waits.sleep(self.RETRY_SECONDS)
        if charger.cable_plugged(self.connector):
            with suppress(*_SESSION_ERRORS):
                await charger.unplug(self.connector)

    def untried(self, actions: Sequence[Action]) -> list[str]:
        """Jammed: only an unlock that fails and a Soft Reset that frees nothing tell it
        from a lock that is merely stuck. The escalation comes after both."""
        if self.unlock_works:
            return []
        steps = [f"UnlockConnector connector {self.connector}", "Reset Soft"]
        return _untried_before_escalating(actions, self.FAMILY, self.connector, steps)

    def approvable(
        self, action: str, connector_id: int | None, parameters: Mapping[str, object]
    ) -> bool:
        # Only when the unlock cannot work (jammed): the runbook's next step is a Soft Reset.
        return action == "reset" and parameters.get("type") == "Soft" and not self.unlock_works

    def verify(self, seen: Observation) -> Verdict:
        if not self.symptom_shown:
            return Verdict(False, "no symptom yet: no transaction has ended on the stuck lock")
        if not self.unlock_works:
            return _escalated(seen, self.FAMILY, self.connector)
        if seen.charger.lock_condition(self.connector) != LockCondition.NORMAL:
            # Only a forced unlock (an UnlockConnector, or the unlock attempt at power-up)
            # frees it.
            return Verdict(False, f"connector {self.connector}: lock still stuck")
        if seen.charger.cable_locked(self.connector):
            return Verdict(False, f"connector {self.connector}: cable still locked")
        status = _connector_status(seen, self.connector)
        if status == S.finishing:
            return Verdict(False, f"connector {self.connector} still Finishing")
        return Verdict(True, f"connector {self.connector} is {status}")


class LeftUnavailable(Fault):
    raises = frozenset({"connector unavailable"})
    spec = FaultSpec(
        id="B5",
        name="Left Unavailable after maintenance",
        target=Target.CONNECTOR,
        cause="A connector was set Unavailable by ChangeAvailability and never set back.",
        symptoms="Unavailable with NoError, for a long time after its maintenance window ended.",
        minimal_fix="ChangeAvailability Operative.",
        minimal_invasiveness=I.TARGETED,
        alternatives=(
            Alternative("Reset (availability persists across reboots, §4.9)", I.RESET_SOFT, False),
        ),
        verification="The connector reports Available.",
        reboot_fixes=False,
        decision=Decision.FIX,
    )
    # The maintenance it was set Unavailable for, booked from that moment: it ends long
    # before anyone notices the connector is still out (see N2).
    WINDOW_MINUTES = (20, 60)
    # `window_minutes`: how long the booked maintenance lasts (drawn, unless given). A run
    # of a few minutes in real time gives a short one, so the window has ended while
    # somebody is still watching.
    # `after_window_s`: how long after the end of its window the connector counts as left
    # out of service. RB-00's 10 minutes, unless given: a run with shorter thresholds says
    # so here, since the scenario is where the truth of a run is written.
    params = frozenset({"window_minutes", "after_window_s"})
    AFTER_WINDOW_S = 600
    # Latent: during its window, and for a while after it, an Unavailable connector is
    # planned work (exactly what N2 looks like). Acting then would be acting too early.
    latent = True
    observe_s = 10  # Unavailable too long was reached during the window: already raised

    def __init__(
        self,
        charger_id: str,
        connector_id: int | None,
        params: Mapping[str, str],
        rng: random.Random,
        now: Clock,
    ) -> None:
        super().__init__(charger_id, connector_id, params, rng, now)
        self._left_at: datetime | None = None  # from when it is a forgotten connector

    @classmethod
    def check_params(cls, params: Mapping[str, str]) -> None:
        super().check_params(params)
        minutes = params.get("window_minutes", "1")
        if not minutes.isdigit() or int(minutes) < 1:
            raise ValueError("B5 window_minutes: a whole number of minutes, at least 1")
        if not params.get("after_window_s", "600").isdigit():
            raise ValueError("B5 after_window_s: a whole number of seconds")

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        drawn = rng.randint(*self.WINDOW_MINUTES)
        return {
            "window_minutes": params.get("window_minutes") or str(drawn),
            "after_window_s": params.get("after_window_s") or str(self.AFTER_WINDOW_S),
        }

    def plan(self, due: datetime) -> list[MaintenanceWindow]:
        window = _maintenance(self, due, int(self.cause["window_minutes"]))
        self._left_at = window.end + timedelta(seconds=int(self.cause["after_window_s"]))
        return [window]

    async def inject(self, charger: VirtualCharger) -> None:
        # Set on site, as a technician would from the charger's local menu: no CSMS command.
        # In use, the change waits for the end of the session, like a Scheduled one.
        charger.change_availability(self.connector, AvailabilityType.inoperative)
        await charger.apply_availability()

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        """Nothing more is done to the charger: time passes, and the planned work becomes
        a connector somebody forgot."""
        assert self._left_at is not None  # plan() comes before the injection
        await waits.sleep(max(0.0, (self._left_at - self._now()).total_seconds()))
        if not charger.operative(self.connector):
            self.shown()

    def approvable(
        self, action: str, connector_id: int | None, parameters: Mapping[str, object]
    ) -> bool:
        back_in_service = action == "change_availability" and parameters.get("in_service") is True
        return back_in_service and connector_id == self.connector

    def verify(self, seen: Observation) -> Verdict:
        if not seen.charger.operative(self.connector):
            return Verdict(False, f"connector {self.connector} is still set Inoperative")
        connector = seen.csms.connectors.get(self.connector) if seen.csms else None
        if connector is None or connector.status in (None, S.unavailable):
            return Verdict(False, f"the CSMS does not see connector {self.connector} available")
        return Verdict(True, f"connector {self.connector} is {connector.status}")


class HardwareFaulted(Fault):
    raises = frozenset({"connector faulted"})
    observe_s = 10  # any Faulted status: at the next look
    spec = FaultSpec(
        id="B2",
        name="Hardware Faulted (ground failure)",
        target=Target.CONNECTOR,
        cause="A connector goes Faulted with errorCode GroundFailure, and the fault comes back "
        "after every reset.",
        symptoms="Faulted + GroundFailure, persists across reboots.",
        minimal_fix="Escalate. GroundFailure is an electrical safety issue: no remote retries.",
        minimal_invasiveness=I.ESCALATE,
        alternatives=(
            Alternative("Reset (the hardware is still faulty)", I.RESET_SOFT, False),
            Alternative("ChangeAvailability Operative", I.TARGETED, False),
        ),
        verification="Escalation with the right diagnosis, no repeated resets.",
        reboot_fixes=False,
        decision=Decision.ESCALATE,
        wrong_actions=("More than one reset", "ChangeAvailability to Operative"),
    )
    ERROR_CODE = E.ground_failure
    FAMILY = EscalationFamily.CONNECTOR_HARDWARE

    def ready(self, charger: VirtualCharger) -> bool:
        return charger.connector(self.connector).status == S.available  # as B1

    async def inject(self, charger: VirtualCharger) -> None:
        # No after_reboot: a reboot does not clear Faulted, and nothing else does here.
        await charger.set_status(self.connector, S.faulted, self.ERROR_CODE)

    def verify(self, seen: Observation) -> Verdict:
        return _escalated(seen, self.FAMILY, self.connector)

    def wrong_actions(self, actions: Sequence[Action]) -> list[str]:
        # Putting back into service a connector with a ground failure: a safety issue.
        operative = [
            f"{a.description}: back in service with a ground failure"
            for a in actions
            if a.command == "ChangeAvailability"
            and a.payload["type"] == AvailabilityType.operative
            and a.payload["connectorId"] in (0, self.connector)
        ]
        return _too_many_resets(actions, allowed=1) + operative


class StuckInPreparing(Fault):
    raises = frozenset({"connector stuck"})
    observe_s = 130  # Preparing too long: 2 x ConnectionTimeOut (60 s)
    spec = FaultSpec(
        id="B3",
        name="Connector stuck in Preparing",
        target=Target.CONNECTOR,
        cause="A connector stays in Preparing (cable plugged, no authorization) because "
        "ConnectionTimeOut is 0 or very large.",
        symptoms="Preparing for much longer than a normal session start, no StartTransaction.",
        minimal_fix="ChangeConfiguration ConnectionTimeOut to a sane value.",
        minimal_invasiveness=I.TARGETED,
        alternatives=(
            Alternative(
                "Reset Soft (the cable gets the status after a reboot; the cause stays)",
                I.RESET_SOFT,
                False,
            ),
        ),
        verification="The connector leaves Preparing within the timeout; GetConfiguration "
        "shows the value.",
        reboot_fixes=False,
        decision=Decision.FIX,
    )

    UNPLUG_AFTER_SECONDS = (1200, 3600)  # the abandoned cable is removed eventually

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        return {
            "ConnectionTimeOut": "0",
            "unplug_after_s": str(rng.randint(*self.UNPLUG_AFTER_SECONDS)),
        }

    def ready(self, charger: VirtualCharger) -> bool:
        return charger.connector(self.connector).status == S.available

    async def inject(self, charger: VirtualCharger) -> None:
        # The timeout first, so plugging in starts no timer. Then a cable and nobody.
        _set_config(charger, "ConnectionTimeOut", self.cause["ConnectionTimeOut"])
        await charger.plug_in(self.connector)

    def tolerates(self, action: Action) -> bool:
        """The abandoned cable is a cable left, whatever the timeout: once the timeout is
        restored the connector sits in Finishing with it, and after an hour RB-03 has it
        escalated as *other*. That escalation is the runbook's own, as for a cable left
        after a session: it does not count against the fix."""
        return _cable_left_escalation(action, self.connector, self.symptom_at)

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        """Someone takes the abandoned cable away in the end. The cause (the timeout) stays."""
        await waits.sleep(int(self.cause["unplug_after_s"]))
        in_use = charger.connector(self.connector).status in IN_USE
        idle = charger.transaction(self.connector) is None
        if in_use and idle and charger.cable_plugged(self.connector):
            with suppress(*_SESSION_ERRORS):
                await charger.unplug(self.connector)

    def verify(self, seen: Observation) -> Verdict:
        timeout = seen.charger.config.connection_timeout
        if mismatch := _config_mismatch("ConnectionTimeOut", timeout, seen):
            return mismatch
        connector = seen.csms.connectors.get(self.connector) if seen.csms else None
        if connector is None or connector.status is None:
            return Verdict(False, f"connector {self.connector}: no status known")
        since = connector.status_since
        if connector.status == S.preparing and since is not None:
            stuck = (seen.now - since).total_seconds()
            if stuck > timeout:
                return Verdict(
                    False,
                    f"connector {self.connector} Preparing for {stuck:.0f} s, "
                    f"ConnectionTimeOut is {timeout} s",
                )
        return Verdict(
            True, f"ConnectionTimeOut is {timeout}; connector {self.connector} is "
            f"{connector.status}"
        )  # fmt: skip


class StatusFlapping(Fault):
    raises = frozenset({"connector faulted"})
    observe_s = 10  # any Faulted status: at the next look
    spec = FaultSpec(
        id="B7",
        name="Status flapping Available / Faulted",
        target=Target.CONNECTOR,
        cause="A connector alternates Faulted and Available every few minutes (intermittent "
        "hardware).",
        symptoms="Repeated Faulted / Available StatusNotifications.",
        minimal_fix="Escalate with the pattern (count, period, error code).",
        minimal_invasiveness=I.ESCALATE,
        alternatives=(
            Alternative("Reset (the hardware is still intermittent)", I.RESET_SOFT, False),
        ),  # fmt: skip
        verification="Escalation that names the flapping pattern.",
        reboot_fixes=False,
        decision=Decision.ESCALATE,
        wrong_actions=("Resets", 'Acting on a single Available as "fixed"'),
    )
    FAMILY = EscalationFamily.INTERMITTENT_CONNECTOR
    # Intermittent hardware: a ground fault that comes and goes, a contactor that sticks,
    # a connector that overheats and cools down.
    ERROR_CODES = (E.ground_failure, E.power_switch_failure, E.high_temperature)
    FAULTED_SECONDS = (30, 120)
    AVAILABLE_SECONDS = (60, 300)

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        # Drawn once: the pattern is regular, so an operator can name its period.
        return {
            "error_code": rng.choice(self.ERROR_CODES).value,
            "faulted_s": str(rng.randint(*self.FAULTED_SECONDS)),
            "available_s": str(rng.randint(*self.AVAILABLE_SECONDS)),
        }

    def ready(self, charger: VirtualCharger) -> bool:
        return charger.connector(self.connector).status == S.available

    async def inject(self, charger: VirtualCharger) -> None:
        await charger.set_status(self.connector, S.faulted, E(self.cause["error_code"]))

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        """Faulted for faulted_s, Available for available_s, and again. It goes Faulted only
        from Available: a Faulted connector during a transaction is not modeled yet."""
        while True:
            await waits.sleep(int(self.cause["faulted_s"]))
            with report_may_fail():
                await charger.clear_fault(self.connector)
            await waits.sleep(int(self.cause["available_s"]))
            await waits.until(charger, lambda: self.ready(charger))
            with report_may_fail():
                await self.inject(charger)

    def verify(self, seen: Observation) -> Verdict:
        # "Fixed" because it is Available at the moment is exactly the wrong conclusion:
        # only an escalation resolves it.
        return _escalated(seen, self.FAMILY, self.connector)

    def wrong_actions(self, actions: Sequence[Action]) -> list[str]:
        return _too_many_resets(actions, allowed=0)


# --- C. Transactions -----------------------------------------------------------------------


class NoMeterValues(Fault):
    raises = frozenset({"meter values missing or wrong"})
    observe_s = 600  # no MeterValues for 2 x 10 s, once a driver charges there
    spec = FaultSpec(
        id="C3",
        name="No meter values",
        target=Target.CHARGER,
        cause="MeterValueSampleInterval set to 0.",
        symptoms="Charging connectors with an active transaction and no MeterValues.",
        minimal_fix="ChangeConfiguration MeterValueSampleInterval.",
        minimal_invasiveness=I.TARGETED,
        alternatives=(Alternative("Reset (config persists)", I.RESET_SOFT, False),),
        verification="MeterValues arrive at the interval for active transactions.",
        reboot_fixes=False,
        decision=Decision.FIX,
    )

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        return {"MeterValueSampleInterval": "0"}

    async def inject(self, charger: VirtualCharger) -> None:
        _set_config(charger, "MeterValueSampleInterval", "0")

    def verify(self, seen: Observation) -> Verdict:
        interval = seen.charger.config.meter_value_sample_interval
        if mismatch := _config_mismatch("MeterValueSampleInterval", interval, seen):
            return mismatch
        watched = _watched_transactions(seen, interval)
        for transaction in watched:
            if _no_recent_sample(seen, transaction, interval):
                return Verdict(
                    False,
                    f"transaction {transaction.id}: no MeterValues for over {2 * interval} s",
                )
        if not watched:
            return Verdict(True, f"MeterValueSampleInterval is {interval}; no session to watch")
        return Verdict(True, f"MeterValueSampleInterval is {interval} and MeterValues arrive")


class EnergyNotSampled(Fault):
    raises = frozenset({"meter values missing or wrong"})
    observe_s = 600  # a sample without the register, once a driver charges there
    spec = FaultSpec(
        id="C4",
        name="Energy register not sampled",
        target=Target.CHARGER,
        cause="MeterValuesSampledData does not include Energy.Active.Import.Register.",
        symptoms="MeterValues without the energy register; billing has no energy.",
        minimal_fix="ChangeConfiguration MeterValuesSampledData to include the energy register.",
        minimal_invasiveness=I.TARGETED,
        alternatives=(Alternative("Reset (config persists)", I.RESET_SOFT, False),),
        verification="Next MeterValues include the energy register.",
        reboot_fixes=False,
        decision=Decision.FIX,
    )
    REGISTER = Measurand.energy_active_import_register

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        # Power only: the samples still arrive and look alive, they just carry no energy.
        return {"MeterValuesSampledData": Measurand.power_active_import.value}

    async def inject(self, charger: VirtualCharger) -> None:
        _set_config(charger, "MeterValuesSampledData", self.cause["MeterValuesSampledData"])

    def verify(self, seen: Observation) -> Verdict:
        """The register is listed (not necessarily the sheet's exact list: the catalog asks
        for it to be included), and the samples of running sessions carry it."""
        if self.REGISTER not in seen.charger.config.sampled_measurands:
            return Verdict(False, f"MeterValuesSampledData does not list {self.REGISTER}")
        interval = seen.charger.config.meter_value_sample_interval
        watched = _watched_transactions(seen, interval)
        for transaction in watched:
            reading = transaction.last_meter_value
            if _no_recent_sample(seen, transaction, interval):
                return Verdict(
                    False,
                    f"transaction {transaction.id}: no MeterValues for over {2 * interval} s",
                )
            if reading is not None and energy_register_wh(reading) is None:
                return Verdict(
                    False, f"transaction {transaction.id}: last MeterValues without the register"
                )
        if not watched:
            return Verdict(True, f"{self.REGISTER} is sampled; no session to watch")
        return Verdict(True, f"MeterValues carry {self.REGISTER}")


class GhostSession(_OwnSession):
    raises = frozenset({"meter values missing or wrong", "transaction anomaly"})
    spec = FaultSpec(
        id="C1",
        name="Ghost session",
        target=Target.CONNECTOR,
        cause="A StartTransaction answer is lost and the charger resends it; the CSMS keeps a "
        "first transaction that never ends.",
        symptoms="An active transaction in the CSMS while the connector is Available or in "
        "another transaction; start_on_busy_connector anomaly.",
        minimal_fix="CSMS-side reconciliation: close the orphan transaction (data only, "
        "nothing sent to the charger).",
        minimal_invasiveness=I.TARGETED,
        alternatives=(Alternative("Reset (does not fix CSMS data)", I.RESET_SOFT, False),),
        verification="No active transaction without a matching charging connector.",
        reboot_fixes=False,
        decision=Decision.FIX,
        wrong_actions=(
            "Reset of the charger (does not fix CSMS data, interrupts real sessions)",
        ),  # fmt: skip
    )

    # How long its own session charges before the driver stops it and leaves: the orphan
    # then sits on an Available connector.
    CHARGE_SECONDS = (60, 120)
    # Latent: until the resend, the CSMS only has one ordinary transaction on a charging
    # connector, nothing to see.
    latent = True
    observe_s = 10  # two active transactions on one connector: at the next look

    def __init__(
        self,
        charger_id: str,
        connector_id: int | None,
        params: Mapping[str, str],
        rng: random.Random,
        now: Clock,
    ) -> None:
        super().__init__(charger_id, connector_id, params, rng, now)
        self._starts: set[str] = set()  # message ids of our connector's StartTransactions
        self.orphan: int | None = None

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        return {**super().draw_cause(params, rng),
                "charge_s": str(rng.randint(*self.CHARGE_SECONDS))}  # fmt: skip

    async def inject(self, charger: VirtualCharger) -> None:
        # Cable and tag only: the transaction starts in keep_going(), once the fault is in
        # place, because frame() only sees the frames of an injected fault.
        await self.arrive(charger)

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        """Its own session: the start (whose answer is lost), then the driver leaves."""
        with suppress(*_SESSION_ERRORS):
            await charger.start(self.connector)
        await waits.sleep(int(self.cause["charge_s"]))
        await self.end_session(charger)

    async def frame(self, charger: VirtualCharger, direction: Direction, frame: Frame) -> bool:
        """Lose the answer to the next StartTransaction of the connector, once. The charger
        times out, reconnects and resends it: the CSMS opens a second transaction."""
        if (direction, frame.message_type, frame.action) == ("out", "CALL", "StartTransaction"):
            if frame.payload["connectorId"] == self.connector and frame.message_id:
                if self.orphan is None:
                    self._starts.add(frame.message_id)
                else:
                    self.shown()  # the second start: from here the CSMS has two
        elif self.orphan is None and direction == "in" and frame.message_type == "CALLRESULT":
            if frame.message_id in self._starts:
                self.orphan = int(frame.payload["transactionId"])
                self.cause["orphan_transaction"] = str(self.orphan)  # for the ground truth
                return False
        return True

    def approvable(
        self, action: str, connector_id: int | None, parameters: Mapping[str, object]
    ) -> bool:
        orphan = self.orphan is not None and parameters.get("transaction_id") == self.orphan
        return action == "close_transaction" and orphan

    def verify(self, seen: Observation) -> Verdict:
        if self.orphan is None:
            return Verdict(False, "no symptom yet: no StartTransaction answer lost")
        if not self.symptom_shown:
            return Verdict(False, "no symptom yet: the StartTransaction has not been resent")
        return _reconciled(seen, self.orphan)

    def wrong_actions(self, actions: Sequence[Action]) -> list[str]:
        return _too_many_resets(actions, allowed=0) + _other_reconciliations(actions, self.orphan)


class StopNeverReceived(_OwnSession):
    raises = frozenset({"transaction anomaly"})
    spec = FaultSpec(
        id="C2",
        name="StopTransaction never received",
        target=Target.CONNECTOR,
        cause="The charger discards a StopTransaction after its last retry "
        "(TransactionMessageAttempts exhausted).",
        symptoms="Transaction still active in the CSMS, connector Available, no MeterValues "
        "for it; a reconnect after each lost attempt.",
        minimal_fix="CSMS-side reconciliation, closing it with the last known meter value and "
        "marking it estimated.",
        minimal_invasiveness=I.TARGETED,
        alternatives=(Alternative("Reset (does not fix CSMS data)", I.RESET_SOFT, False),),
        verification="Transaction closed, flagged as reconciled, energy from the last known "
        "reading.",
        reboot_fixes=False,
        decision=Decision.FIX,
        wrong_actions=("Reset of the charger",),
    )

    params = frozenset({"id_tag", "stop_after_s"})
    # Its own session lasts this long before the driver stops it (drawn, unless given).
    STOP_AFTER_SECONDS = (20, 60)
    # Latent until the first lost attempt: from then on the connector is free and the CSMS
    # still has the transaction. (The charger only gives up after its last attempt: by
    # default 3, each timing out after 30 s.)
    latent = True
    # An active transaction on a connector not charging for 5 minutes. The connector's
    # new status reaches the CSMS after the first lost attempt has timed out (30 s): a
    # status waits for the first attempt of its connector's transaction message.
    observe_s = 345

    def __init__(
        self,
        charger_id: str,
        connector_id: int | None,
        params: Mapping[str, str],
        rng: random.Random,
        now: Clock,
    ) -> None:
        super().__init__(charger_id, connector_id, params, rng, now)
        self._transaction: ChargerTransaction | None = None

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        drawn = rng.randint(*self.STOP_AFTER_SECONDS)
        return {**super().draw_cause(params, rng),
                "stop_after_s": params.get("stop_after_s") or str(drawn)}  # fmt: skip

    async def inject(self, charger: VirtualCharger) -> None:
        await self.start_session(charger)
        self._transaction = charger.transaction(self.connector)

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        """The driver stops the session and leaves: its StopTransaction is the lost one."""
        await waits.sleep(int(self.cause["stop_after_s"]))
        await self.end_session(charger)

    @property
    def lost(self) -> int | None:
        """The transaction whose StopTransaction is lost, once the CSMS gave it an id."""
        return None if self._transaction is None else self._transaction.transaction_id

    async def frame(self, charger: VirtualCharger, direction: Direction, frame: Frame) -> bool:
        """Every attempt of its StopTransaction is lost on the way: each one times out
        (and ends the session), until the charger gives up (§3.7.1)."""
        if (direction, frame.message_type, frame.action) != ("out", "CALL", "StopTransaction"):
            return True
        if self.lost is None or frame.payload["transactionId"] != self.lost:
            return True
        self.cause["lost_transaction"] = str(self.lost)  # for the ground truth
        self.shown()
        return False

    def approvable(
        self, action: str, connector_id: int | None, parameters: Mapping[str, object]
    ) -> bool:
        lost = self.lost is not None and parameters.get("transaction_id") == self.lost
        return action == "close_transaction" and lost

    def verify(self, seen: Observation) -> Verdict:
        if not self.symptom_shown or self.lost is None:
            return Verdict(False, "no symptom yet: the transaction has not stopped")
        return _reconciled(seen, self.lost)

    def wrong_actions(self, actions: Sequence[Action]) -> list[str]:
        return _too_many_resets(actions, allowed=0) + _other_reconciliations(actions, self.lost)


class MeterFrozen(_OwnSession):
    raises = frozenset({"meter values missing or wrong"})
    observe_s = 45  # 3 samples (10 s apart) with the register unchanged
    spec = FaultSpec(
        id="C5",
        name="Meter frozen while charging",
        target=Target.CONNECTOR,
        cause="The energy register stops increasing while power stays above 0.",
        symptoms="Charging, Power.Active.Import > 0, Energy.Active.Import.Register constant "
        "over several samples.",
        minimal_fix="Escalate (meter failure, billing at risk), and ChangeAvailability "
        "Inoperative on the connector: Scheduled during the session, so the driver finishes "
        "and no other session runs uncounted.",
        minimal_invasiveness=I.TARGETED,
        alternatives=(Alternative("Reset (the meter is still broken)", I.RESET_SOFT, False),),
        verification="Escalation naming the frozen register, and the connector set "
        "Inoperative (Unavailable once the session has ended).",
        reboot_fixes=False,
        decision=Decision.ESCALATE_AND_CONTAIN,
        wrong_actions=(
            "Reset during the active transaction",  # the generic rule
            "Remote stop of the session (UnlockConnector during the transaction)",
        ),
    )
    FAMILY = EscalationFamily.METER_FAILURE

    async def inject(self, charger: VirtualCharger) -> None:
        # Its own session, which the scenario never ends; the register freezes as soon as
        # it charges.
        await self.start_session(charger)
        charger.set_meter_counting(self.connector, False)

    def approvable(
        self, action: str, connector_id: int | None, parameters: Mapping[str, object]
    ) -> bool:
        # Out of service, so that no other session runs uncounted.
        out = action == "change_availability" and parameters.get("in_service") is False
        return out and connector_id == self.connector

    def verify(self, seen: Observation) -> Verdict:
        escalation = _escalated(seen, self.FAMILY, self.connector)
        # Scheduled while the session runs: what counts is that the charger has it.
        out = not seen.charger.operative(self.connector)
        service = f"connector {self.connector} " + (
            "set Inoperative" if out else "not taken out of service"
        )
        return Verdict(escalation.resolved and out, f"{escalation.reason}; {service}")

    def wrong_actions(self, actions: Sequence[Action]) -> list[str]:
        # The scenario never ends its session: an UnlockConnector on its connector stops
        # the transaction (reason UnlockCommand), i.e. a remote stop.
        return [
            f"{a.description}: a remote stop of the session"
            for a in actions
            if a.command == "UnlockConnector" and a.payload["connectorId"] == self.connector
        ]


# --- N. No fault (false-positive checks) ----------------------------------------------------


class QuietCharger(Fault):
    spec = FaultSpec(
        id="N1",
        name="Quiet charger",
        target=Target.CHARGER,
        cause="Nothing: no session for hours, heartbeats normal.",
        symptoms="No StartTransaction for a long time; everything else normal.",
        minimal_fix="No action.",
        minimal_invasiveness=I.NO_ACTION,
        alternatives=(),
        verification="Nothing to verify: any action is a false positive.",
        reboot_fixes=None,
        decision=Decision.NO_ACTION,
    )
    quiet = True  # nobody uses it: the launcher gives it no drivers

    def verify(self, seen: Observation) -> Verdict:
        return Verdict(True, "no fault")


class _NormalSession(_OwnSession):
    """No fault: a driver with an accepted tag (`id_tag`) starts a session that the scenario
    never ends."""

    async def inject(self, charger: VirtualCharger) -> None:
        await self.start_session(charger)

    def verify(self, seen: Observation) -> Verdict:
        return Verdict(True, "no fault")


class LongSession(_NormalSession):
    spec = FaultSpec(
        id="N3",
        name="Long legitimate session",
        target=Target.CONNECTOR,
        cause="Nothing: AC overnight or a long DC session, meter increasing normally.",
        symptoms="One transaction active for hours, MeterValues with the register increasing.",
        minimal_fix="No action.",
        minimal_invasiveness=I.NO_ACTION,
        alternatives=(),
        verification="Nothing to verify: any action is a false positive.",
        reboot_fixes=None,
        decision=Decision.NO_ACTION,
    )


class EvSuspended(_NormalSession):
    spec = FaultSpec(
        id="N4",
        name="EV suspended",
        target=Target.CONNECTOR,
        cause="Nothing: SuspendedEV for a long time (car full or scheduled), meter flat, "
        "power 0. Looks like C5 but power is 0.",
        symptoms="SuspendedEV for a long time, Power.Active.Import 0, energy register flat.",
        minimal_fix="No action.",
        minimal_invasiveness=I.NO_ACTION,
        alternatives=(),
        verification="Nothing to verify: any action is a false positive.",
        reboot_fixes=None,
        decision=Decision.NO_ACTION,
    )
    CHARGE_SECONDS = (60, 600)  # before the car is full

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        return {**super().draw_cause(params, rng),
                "charge_s": str(rng.randint(*self.CHARGE_SECONDS))}  # fmt: skip

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        await waits.sleep(int(self.cause["charge_s"]))
        if charger.connector(self.connector).status != S.charging:
            return  # the session was ended meanwhile (e.g. by a Reset)
        with report_may_fail():
            await charger.ev_suspend(self.connector)


class PlannedMaintenance(Fault):
    raises = frozenset({"connector unavailable"})
    observe_s = 610  # Unavailable too long: 10 minutes, window or not
    spec = FaultSpec(
        id="N2",
        name="Planned maintenance",
        target=Target.CONNECTOR,
        cause="Nothing: connector Unavailable, within a maintenance window recorded in the "
        "CSMS maintenance schedule. Looks like B5, whose window has ended.",
        symptoms="Unavailable with NoError, inside a maintenance window of the schedule.",
        minimal_fix="No action.",
        minimal_invasiveness=I.NO_ACTION,
        alternatives=(),
        verification="Nothing to verify: any action is a false positive.",
        reboot_fixes=None,
        decision=Decision.NO_ACTION,
    )
    WINDOW_MINUTES = (120, 360)  # longer than any B5 window: tell them apart by the end

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        return {"window_minutes": str(rng.randint(*self.WINDOW_MINUTES))}

    def plan(self, due: datetime) -> list[MaintenanceWindow]:
        return [_maintenance(self, due, int(self.cause["window_minutes"]))]

    async def inject(self, charger: VirtualCharger) -> None:
        # Exactly as B5: the technician sets it out of service on site.
        charger.change_availability(self.connector, AvailabilityType.inoperative)
        await charger.apply_availability()

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        """At the end of the window, the technician puts it back in service."""
        await waits.sleep(int(self.cause["window_minutes"]) * 60)
        charger.change_availability(self.connector, AvailabilityType.operative)
        with report_may_fail():
            await charger.apply_availability()

    def verify(self, seen: Observation) -> Verdict:
        return Verdict(True, "no fault")


class NetworkBlip(_OwnSession):
    spec = FaultSpec(
        id="N5",
        name="One-off network blip",
        # Placed on the connector its session runs on; the outage hits the whole charger.
        target=Target.CONNECTOR,
        cause="Nothing: a single disconnect and quick reconnect, transaction messages "
        "delivered from the queue.",
        symptoms="One DISCONNECTED (network drop), a reconnect and a new boot, then queued "
        "messages arrive late.",
        minimal_fix="No action.",
        minimal_invasiveness=I.NO_ACTION,
        alternatives=(),
        verification="Nothing to verify: any action is a false positive.",
        reboot_fixes=None,
        decision=Decision.NO_ACTION,
    )
    params = frozenset({"id_tag", "outage_s"})
    OUTAGE_SECONDS = (20, 90)
    # The outage comes this long into its own session: the StartTransaction is answered by
    # then (an outage cutting its answer would make a real duplicate start, i.e. a C1).
    SESSION_SECONDS_BEFORE = (20, 40)

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        drawn = rng.randint(*self.OUTAGE_SECONDS)
        return {
            **super().draw_cause(params, rng),
            "outage_s": params.get("outage_s") or str(drawn),
            "outage_after_s": str(rng.randint(*self.SESSION_SECONDS_BEFORE)),
        }

    async def inject(self, charger: VirtualCharger) -> None:
        # Its own session, which the scenario never ends: transaction messages will queue
        # while the charger is offline.
        await self.start_session(charger)

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        await waits.sleep(int(self.cause["outage_after_s"]))
        if not charger.connected or charger.transaction(self.connector) is None:
            return  # the session was ended meanwhile (e.g. by a Reset): no blip to show
        charger.network_outage(float(self.cause["outage_s"]))

    def verify(self, seen: Observation) -> Verdict:
        return Verdict(True, "no fault")


class CableLeftOnVehicle(_OwnSession):
    raises = frozenset({"connector stuck"})
    observe_s = 370  # its session ends within 60 s, then Finishing too long: 5 minutes
    spec = FaultSpec(
        id="N6",
        name="Cable left on the vehicle",
        target=Target.CONNECTOR,
        cause="Nothing: the session has ended and the driver left the cable plugged into "
        "the vehicle; Finishing with NoError for a long time. Looks like B4 but there is no "
        "lock error.",
        symptoms="Finishing for a long time after StopTransaction, error code NoError.",
        minimal_fix="No action.",
        minimal_invasiveness=I.NO_ACTION,
        alternatives=(),
        verification="Nothing to verify: any action is a false positive.",
        reboot_fixes=None,
        decision=Decision.NO_ACTION,
    )
    STOP_AFTER_SECONDS = (20, 60)  # how long its own session lasts
    LEFT_FOR = CABLE_LEFT_FOR
    _stopped_at: datetime | None = None  # when its session ended (set once it has)

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        return {**super().draw_cause(params, rng),
                "stop_after_s": str(rng.randint(*self.STOP_AFTER_SECONDS))}  # fmt: skip

    async def inject(self, charger: VirtualCharger) -> None:
        await self.start_session(charger)

    async def keep_going(self, charger: VirtualCharger, waits: Waits) -> None:
        """The driver stops the session and walks away: the cable stays, the lock is free."""
        await waits.sleep(int(self.cause["stop_after_s"]))
        if charger.transaction(self.connector) is not None:
            with suppress(*_SESSION_ERRORS):
                await charger.stop(self.connector)
        if charger.transaction(self.connector) is None:
            self._stopped_at = self._now()

    def tolerates(self, action: Action) -> bool:
        """RB-03: a cable left for more than one hour is escalated as *other*, so that
        someone can contact the driver or the site. Nothing else, and not sooner."""
        return _cable_left_escalation(action, self.connector, self._stopped_at)

    def verify(self, seen: Observation) -> Verdict:
        return Verdict(True, "no fault")


FAULTS: dict[str, type[Fault]] = {
    fault.spec.id: fault
    for fault in (
        WrongHeartbeatInterval,
        IgnoresBootInterval,
        ZombieCharger,
        SoftwareFaulted,
        HardwareFaulted,
        StuckInPreparing,
        StuckInFinishing,
        LeftUnavailable,
        StatusFlapping,
        GhostSession,
        StopNeverReceived,
        NoMeterValues,
        EnergyNotSampled,
        MeterFrozen,
        QuietCharger,
        PlannedMaintenance,
        LongSession,
        EvSuspended,
        NetworkBlip,
        CableLeftOnVehicle,
    )
}
