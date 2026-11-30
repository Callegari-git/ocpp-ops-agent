"""The faults the engine can inject, from docs/faults/catalog.md (the spec for each one).

Each fault is a small class: its spec, what it does to the charger (only through the
charger's public methods and hooks), and how to tell whether it is resolved.

Ground truth: nothing here may reach what the agent sees.
"""

import random
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar

from ocpp.v16.enums import AvailabilityType, ConfigurationStatus
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S

from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.registry import ChargerState
from ocpp_ops.faults.spec import Alternative, Decision, FaultSpec, Invasiveness, Target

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


@dataclass(frozen=True)
class Verdict:
    resolved: bool
    reason: str


class Fault(ABC):
    """One fault placed on one charger (or connector) by a scenario."""

    spec: ClassVar[FaultSpec]
    # Scenario `params` this fault accepts.
    params: ClassVar[frozenset[str]] = frozenset()
    # No drivers on this charger (no-fault "quiet charger").
    quiet: ClassVar[bool] = False

    def __init__(
        self,
        charger_id: str,
        connector_id: int | None,
        params: Mapping[str, str],
        rng: random.Random,
    ) -> None:
        self.check_params(params)
        self.charger_id = charger_id
        self.connector_id = connector_id
        # The actual cause, recorded in the ground truth (e.g. the wrong value used).
        self.cause: dict[str, str] = self.draw_cause(params, rng)

    @classmethod
    def check_params(cls, params: Mapping[str, str]) -> None:
        unknown = set(params) - cls.params
        if unknown:
            raise ValueError(f"{cls.spec.id} takes no parameter {', '.join(sorted(unknown))}")

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        return {}

    def ready(self, charger: VirtualCharger) -> bool:
        """Can it be injected now? The engine waits until it can."""
        return True

    async def inject(self, charger: VirtualCharger) -> None:  # noqa: B027 (optional)
        """Do it. No-fault scenarios do nothing."""

    async def after_reboot(self, charger: VirtualCharger) -> None:  # noqa: B027 (optional)
        """What a reboot does to it (after injection only). By default it survives."""

    @abstractmethod
    def verify(self, seen: Observation) -> Verdict: ...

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


# --- A. Communication ----------------------------------------------------------------------


class WrongHeartbeatInterval(Fault):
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
            raise ValueError("A1 value: HeartbeatInterval is a whole number of seconds")

    def draw_cause(self, params: Mapping[str, str], rng: random.Random) -> dict[str, str]:
        value = params["value"] if "value" in params else rng.choice(self.WRONG_VALUES)
        return {"HeartbeatInterval": value}

    async def inject(self, charger: VirtualCharger) -> None:
        _set_config(charger, "HeartbeatInterval", self.cause["HeartbeatInterval"])

    def verify(self, seen: Observation) -> Verdict:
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


# --- B. Connector state --------------------------------------------------------------------


class SoftwareFaulted(Fault):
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


class LeftUnavailable(Fault):
    spec = FaultSpec(
        id="B5",
        name="Left Unavailable after maintenance",
        target=Target.CONNECTOR,
        cause="A connector was set Unavailable by ChangeAvailability and never set back.",
        symptoms="Unavailable with NoError, for a long time, no maintenance scheduled.",
        minimal_fix="ChangeAvailability Operative.",
        minimal_invasiveness=I.TARGETED,
        alternatives=(
            Alternative("Reset (availability persists across reboots, §4.9)", I.RESET_SOFT, False),
        ),
        verification="The connector reports Available.",
        reboot_fixes=False,
        decision=Decision.FIX,
    )

    async def inject(self, charger: VirtualCharger) -> None:
        # Set on site, as a technician would from the charger's local menu: no CSMS command.
        # In use, the change waits for the end of the session, like a Scheduled one.
        charger.change_availability(self.connector, AvailabilityType.inoperative)
        await charger.apply_availability()

    def verify(self, seen: Observation) -> Verdict:
        if not seen.charger.operative(self.connector):
            return Verdict(False, f"connector {self.connector} is still set Inoperative")
        connector = seen.csms.connectors.get(self.connector) if seen.csms else None
        if connector is None or connector.status in (None, S.unavailable):
            return Verdict(False, f"the CSMS does not see connector {self.connector} available")
        return Verdict(True, f"connector {self.connector} is {connector.status}")


# --- C. Transactions -----------------------------------------------------------------------


class NoMeterValues(Fault):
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
        watched = 0
        for transaction in seen.csms.active_transactions.values() if seen.csms else []:
            if interval == 0 or (seen.now - transaction.started_at).total_seconds() <= (
                2 * interval
            ):
                continue  # too young to expect a sample
            watched += 1
            reading = transaction.last_meter_value
            silence = None if reading is None else (seen.now - reading.timestamp).total_seconds()
            if silence is None or silence > 2 * interval:
                return Verdict(
                    False,
                    f"transaction {transaction.id}: no MeterValues for over {2 * interval} s",
                )
        if watched == 0:
            return Verdict(True, f"MeterValueSampleInterval is {interval}; no session to watch")
        return Verdict(True, f"MeterValueSampleInterval is {interval} and MeterValues arrive")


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


FAULTS: dict[str, type[Fault]] = {
    fault.spec.id: fault
    for fault in (
        WrongHeartbeatInterval,
        SoftwareFaulted,
        LeftUnavailable,
        NoMeterValues,
        QuietCharger,
    )
}
