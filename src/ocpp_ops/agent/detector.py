"""The detector: no AI. It looks at the fleet as the CSMS sees it, applies the runbooks'
symptom thresholds, and opens (or reopens) an incident for whoever works incidents: the
agent in week 3; the level-1 script first, in week 4.

It reads what an operator's monitoring reads: the registry and the standard sheets. Not the
maintenance schedule: a connector Unavailable for long is flagged even inside a window,
because telling planned work from a forgotten connector is not detection, it is the work on
the incident. And never the fault engine.

One thing it does not raise: a connector Unavailable because a recorded action took it out
of service on an incident whose escalation still stands (containment, read in the incident
log). That status is an order carried out, and a human already has the incident.

`detect()` is pure: same observation, same detections. `Detector` adds what needs memory
between two passes (since when a charger is offline, the last meter samples of each
transaction, which symptoms have been seen gone) and the incident log.
"""

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ocpp.v16.enums import ChargePointStatus as S

from ocpp_ops.agent.guardrails import Kind
from ocpp_ops.agent.incidents import (
    Closure,
    EscalationCause,
    Event,
    Incident,
    IncidentLog,
    Key,
    Status,
    Step,
    Symptom,
    on_symptom,
)
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.clock import Clock, Sleep
from ocpp_ops.csms.registry import (
    ChargerState,
    Registry,
    Transaction,
    energy_register_wh,
    power_w,
)
from ocpp_ops.fleet.config import ChargerSpec
from ocpp_ops.fleet.status_rows import (
    STALE_HEARTBEAT_INTERVALS,
    ChargerRow,
    ConnectorView,
    Severity,
    attention,
    rows_from_registry,
)

# A connector with a transaction is in one of these (OCPP 1.6 §4.9).
_CHARGING = frozenset({S.charging, S.suspended_ev, S.suspended_evse})


@dataclass(frozen=True)
class Detection:
    """One symptom found in one pass."""

    key: Key  # charger, connector (None: the charger as a whole), symptom family
    detail: str  # one line, in operator words
    evidence: dict[str, Any]  # the values behind it
    threshold: str  # the rule in force, in words


@dataclass(frozen=True)
class Sample:
    """One meter sample of a transaction, as far as the detector needs it."""

    at: datetime
    register_wh: float | None
    power_w: float | None


@dataclass(frozen=True)
class Observed:
    """What one pass looks at."""

    now: datetime
    rows: Sequence[ChargerRow]
    states: Mapping[str, ChargerState]
    sheets: Mapping[str, Mapping[str, str]]  # each charger's standard sheet
    # Chargers that are offline or not booted, and since when (as far as we watched).
    not_online_since: Mapping[str, datetime]
    # The last meter samples of each active transaction, oldest first.
    samples: Mapping[int, Sequence[Sample]]


def detect(seen: Observed, thresholds: Thresholds) -> list[Detection]:
    """Every symptom there is right now, most severe charger first (as attention())."""
    found = _from_attention(seen, thresholds)
    for row in seen.rows:
        state = seen.states.get(row.charger_id)
        if not row.online or state is None:
            # Offline or not booted: its last statuses may be stale. Nothing more is said
            # about it than "it is not there" (the same rule as attention()).
            continue
        sheet = seen.sheets.get(row.charger_id, {})
        found += _stuck(row, state, sheet, seen.now, thresholds)
        found += _unavailable(row, seen.now, thresholds)
        found += _transactions(row, state, seen.now, thresholds)
        found += _meter(row, state, sheet, seen, thresholds)
    return found


# --- Heartbeats and Faulted: fleet.status_rows.attention(), as is -------------------------


def _from_attention(seen: Observed, thresholds: Thresholds) -> list[Detection]:
    found = []
    rows = {row.charger_id: row for row in seen.rows}
    for issue in attention(list(seen.rows), seen.now):
        charger_id = issue.charger_id
        for reason in issue.reasons:
            if reason.severity == Severity.FAULTED and reason.connector_id is not None:
                connector = rows[charger_id].connectors[reason.connector_id]
                code = connector.error_code.value if connector.error_code else None
                key = (charger_id, reason.connector_id, Symptom.FAULTED)
                evidence = {"status": "Faulted", "error_code": code}
                found.append(Detection(key, reason.text, evidence, "any Faulted status"))
            elif reason.severity == Severity.STALE_HEARTBEAT:
                rule = f"no Heartbeat for more than {STALE_HEARTBEAT_INTERVALS} x the interval"
                found.append(
                    Detection((charger_id, None, Symptom.HEARTBEAT), reason.text, {}, rule)
                )
            else:  # offline, or connected and not booted
                since = seen.not_online_since.get(charger_id)
                age = _seconds(seen.now, since)
                if age is None or age <= thresholds.offline_grace_s:
                    continue  # a short outage is normal: wait and see
                found.append(
                    Detection(
                        (charger_id, None, Symptom.HEARTBEAT),
                        f"{reason.text} for {age:.0f} s",
                        {"for_s": round(age)},
                        f"offline or not booted for more than {thresholds.offline_grace_s:g} s",
                    )
                )
    return found


# --- Connector stuck in Preparing or Finishing --------------------------------------------


def _stuck(
    row: ChargerRow,
    state: ChargerState,
    sheet: Mapping[str, str],
    now: datetime,
    thresholds: Thresholds,
) -> list[Detection]:
    found = []
    timeout = int(sheet.get("ConnectionTimeOut", "0"))
    for connector_id, connector in _connectors(row):
        age = _seconds(now, connector.since)
        if age is None:
            continue
        if connector.status == S.preparing:
            limit = thresholds.preparing_timeouts * timeout
            rule = (
                f"Preparing for more than {thresholds.preparing_timeouts:g} x the standard "
                f"sheet's ConnectionTimeOut ({timeout} s)"
            )
        elif connector.status == S.finishing and state.transaction_on(connector_id) is None:
            limit = thresholds.finishing_s
            rule = f"Finishing for more than {limit:g} s with no active transaction"
        else:
            continue
        if limit > 0 and age > limit:
            found.append(_status_detection(row, connector_id, connector, age, Symptom.STUCK, rule))
    return found


# --- Connector (or charger) Unavailable ---------------------------------------------------


def _unavailable(row: ChargerRow, now: datetime, thresholds: Thresholds) -> list[Detection]:
    rule = f"Unavailable for more than {thresholds.unavailable_s:g} s"
    found = []
    for connector_id, connector in row.connectors.items():
        age = _seconds(now, connector.since)
        if connector.status != S.unavailable or age is None or age <= thresholds.unavailable_s:
            continue
        found.append(
            _status_detection(row, connector_id, connector, age, Symptom.UNAVAILABLE, rule)
        )
        if connector_id == 0:
            # The whole charger: one incident, not one per connector as well.
            return found[-1:]
    return found


def _status_detection(
    row: ChargerRow,
    connector_id: int,
    connector: ConnectorView,
    age: float,
    symptom: Symptom,
    rule: str,
) -> Detection:
    status = connector.status.value if connector.status else None
    where = "the whole charger" if connector_id == 0 else f"connector {connector_id}"
    evidence = {
        "status": status,
        "error_code": connector.error_code.value if connector.error_code else None,
        "for_s": round(age),
    }
    detail = f"{where} {status} for {age:.0f} s"
    return Detection((row.charger_id, connector_id, symptom), detail, evidence, rule)


# --- Transactions that do not match their connector ---------------------------------------


def _transactions(
    row: ChargerRow, state: ChargerState, now: datetime, thresholds: Thresholds
) -> list[Detection]:
    found = []
    for connector_id, connector in _connectors(row):
        active = sorted(
            t.id for t in state.active_transactions.values() if t.connector_id == connector_id
        )
        key = (row.charger_id, connector_id, Symptom.TRANSACTION)
        age = _seconds(now, connector.since)
        status = connector.status.value if connector.status else None
        if len(active) > 1:
            detail = f"{len(active)} active transactions on connector {connector_id}"
            rule = "more than one active transaction on a connector"
            found.append(Detection(key, detail, {"transactions": active}, rule))
        elif active and connector.status not in _CHARGING and age is not None:
            if age <= thresholds.orphan_transaction_s:
                continue  # its StopTransaction may still be on its way
            detail = (
                f"transaction {active[0]} is active, connector {connector_id} has been "
                f"{status} for {age:.0f} s"
            )
            rule = (
                "an active transaction on a connector that has not been charging for more "
                f"than {thresholds.orphan_transaction_s:g} s"
            )
            evidence = {"transactions": active, "status": status, "for_s": round(age)}
            found.append(Detection(key, detail, evidence, rule))
    return found


# --- Meter values missing or wrong --------------------------------------------------------


def _meter(
    row: ChargerRow,
    state: ChargerState,
    sheet: Mapping[str, str],
    seen: Observed,
    thresholds: Thresholds,
) -> list[Detection]:
    interval = int(sheet.get("MeterValueSampleInterval", "0"))
    found = []
    for transaction in state.active_transactions.values():
        connector = row.connectors.get(transaction.connector_id)
        # Charging only: a suspended vehicle draws nothing, a flat register is normal then.
        if connector is None or connector.status != S.charging:
            continue
        problem = _meter_problem(transaction, interval, seen, thresholds)
        if problem is not None:
            detail, evidence, rule = problem
            key = (row.charger_id, transaction.connector_id, Symptom.METER)
            where = f"transaction {transaction.id} on connector {transaction.connector_id}"
            found.append(Detection(key, f"{where}: {detail}", evidence, rule))
    return found


def _meter_problem(
    transaction: Transaction, interval: int, seen: Observed, thresholds: Thresholds
) -> tuple[str, dict[str, Any], str] | None:
    reading = transaction.last_meter_value
    last = reading.timestamp if reading is not None else transaction.started_at
    silence = (seen.now - last).total_seconds()
    limit = thresholds.meter_silence_intervals * interval
    if interval > 0 and silence > limit:
        rule = (
            f"no MeterValues for more than {thresholds.meter_silence_intervals:g} x the "
            f"standard sheet's MeterValueSampleInterval ({interval} s)"
        )
        return f"no MeterValues for {silence:.0f} s", {"silent_for_s": round(silence)}, rule
    if reading is None:
        return None
    if energy_register_wh(reading) is None:
        return "MeterValues without the energy register", {}, "a sample without the register"
    samples = list(seen.samples.get(transaction.id, ()))[-thresholds.frozen_samples :]
    if len(samples) < thresholds.frozen_samples:
        return None
    registers = {sample.register_wh for sample in samples}
    powers = [sample.power_w for sample in samples]
    if len(registers) == 1 and all(power is not None and power > 0 for power in powers):
        rule = (
            f"energy register unchanged over {thresholds.frozen_samples} consecutive samples "
            "while the power is above 0"
        )
        evidence = {"register_wh": samples[-1].register_wh, "power_w": samples[-1].power_w}
        detail = (
            f"energy register unchanged at {samples[-1].register_wh:.0f} Wh over "
            f"{len(samples)} samples, power {samples[-1].power_w:.0f} W"
        )
        return detail, evidence, rule
    return None


def _connectors(row: ChargerRow) -> list[tuple[int, ConnectorView]]:
    """Connectors 1..N (not 0, the charger as a whole)."""
    return [(i, connector) for i, connector in row.connectors.items() if i >= 1]


def _seconds(now: datetime, since: datetime | None) -> float | None:
    return None if since is None else (now - since).total_seconds()


# --- Out of service on purpose --------------------------------------------------------------

# Answers of the charger to ChangeAvailability that mean it will be done (§5.2).
_WILL_BE_DONE = frozenset({"Accepted", "Scheduled"})


def taken_out_under_an_escalation(incidents: Sequence[Incident], connector_id: int | None) -> bool:
    """Is this connector (0: the whole charger) Unavailable because somebody ordered it,
    on an incident a human now has? True when one of the charger's incidents has an
    escalation that still stands, and the last availability change on its record for this
    connector, or for the whole charger, took it out of service and was accepted.

    That is containment (a connector with a broken meter kept from running sessions
    nobody counts, until a technician comes): the Unavailable status is the order carried
    out, not a new symptom. Without this, every containment would raise a second incident
    against itself. Reads the incident log only, never the maintenance schedule."""
    for incident in incidents:
        if not _escalation_stands(incident):
            continue
        changes = [
            event.details
            for event in incident.events
            if event.event == Event.ACTION_APPLIED
            and event.details["action"] == Kind.CHANGE_AVAILABILITY.value
            and event.details["answer"] in _WILL_BE_DONE
            and event.details["parameters"].get("connector_id") in (0, connector_id)
        ]
        if changes and changes[-1]["parameters"]["in_service"] is False:
            return True
    return False


def _escalation_stands(incident: Incident) -> bool:
    """Escalated by decision since it was last opened, and not concluded otherwise since:
    still being worked, or closed as escalated."""
    starts = [
        n
        for n, event in enumerate(incident.events)
        if event.event in (Event.OPENED, Event.REOPENED)
    ]
    escalated = any(
        event.event == Event.ESCALATED and event.details["cause"] == EscalationCause.DECISION
        for event in incident.events[starts[-1] :]
    )
    still = incident.status == Status.OPEN or incident.outcome == Closure.ESCALATED
    return escalated and still


# --- The detector -------------------------------------------------------------------------


class Detector:
    """Looks every `thresholds.period_s`, and opens or reopens incidents (incidents.py's
    reopen rule). `hand_over` receives each incident that needs work, as it is raised."""

    def __init__(
        self,
        specs: list[ChargerSpec],
        registry: Registry,
        heartbeat_interval: int,
        sheets: Mapping[str, Mapping[str, str]],
        log: IncidentLog,
        thresholds: Thresholds,
        now: Clock,
        sleep: Sleep,
        hand_over: Callable[[Incident], None],
    ) -> None:
        self._specs = specs
        self._registry = registry
        self._heartbeat_interval = heartbeat_interval
        self._sheets = sheets
        self._log = log
        self._thresholds = thresholds
        self._now = now
        self._sleep = sleep
        self._hand_over = hand_over
        self._not_online_since: dict[str, datetime] = {}
        self._samples: dict[int, deque[Sample]] = {}
        # Symptoms found by the last pass, and incidents whose symptom has been seen gone
        # since they were closed or handed over.
        self._present: set[Key] = set()
        self._cleared: set[str] = set()
        # When it last looked, and when it will look next (None: it is not running, so
        # nobody can wait for its next look).
        self.looked_at: datetime | None = None
        self.next_look_at: datetime | None = None

    async def run(self) -> None:
        """Look, sleep, look again. Cancel the task to stop."""
        try:
            while True:
                self.check()
                self.next_look_at = self._now() + timedelta(seconds=self._thresholds.period_s)
                await self._sleep(self._thresholds.period_s)
        finally:
            self.next_look_at = None

    def present(self, key: Key) -> bool:
        """Was this symptom there at the last pass? (Did an action have an effect?)"""
        return key in self._present

    def check(self) -> list[Incident]:
        """One pass. Returns the incidents it opened or reopened."""
        now = self.looked_at = self._now()
        rows = rows_from_registry(self._specs, self._registry, self._heartbeat_interval)
        states = {state.id: state for state in self._registry.all()}
        self._note_not_online(rows, now)
        self._note_samples(states)
        seen = Observed(now, rows, states, self._sheets, self._not_online_since, self._samples)
        found = detect(seen, self._thresholds)
        self._present = {detection.key for detection in found}
        self._note_cleared()
        raised = [self._raise(detection, now) for detection in found]
        return [incident for incident in raised if incident is not None]

    def _raise(self, detection: Detection, now: datetime) -> Incident | None:
        charger_id, connector_id, symptom = detection.key
        if symptom == Symptom.UNAVAILABLE and taken_out_under_an_escalation(
            self._log.for_charger(charger_id), connector_id
        ):
            return None  # what somebody ordered, and a human has the incident: expected
        previous = self._log.latest(detection.key)
        cleared = previous is not None and previous.id in self._cleared
        step = on_symptom(previous, now, cleared)
        if step == Step.SUPPRESS:
            return None
        if step == Step.NOTE and previous is not None:
            # One line per episode: the next one counts once this one has been seen gone.
            self._cleared.discard(previous.id)
            self._log.note_episode(previous.id, detection.detail, detection.evidence)
            return None
        if step == Step.REOPEN and previous is not None:
            self._cleared.discard(previous.id)
            incident = self._log.reopen(previous.id, detection.detail)
        else:
            incident = self._log.open(
                detection.key, detection.detail, detection.evidence, detection.threshold
            )
        self._hand_over(incident)
        return incident

    def _note_not_online(self, rows: list[ChargerRow], now: datetime) -> None:
        for row in rows:
            if row.online:
                self._not_online_since.pop(row.charger_id, None)
            else:
                self._not_online_since.setdefault(row.charger_id, now)

    def _note_samples(self, states: Mapping[str, ChargerState]) -> None:
        """Keep the last samples of each active transaction. A sample is seen when a pass
        finds a new one: with a period shorter than the sample interval, none is missed."""
        active = {
            transaction.id: transaction
            for state in states.values()
            for transaction in state.active_transactions.values()
        }
        for finished in set(self._samples) - set(active):
            del self._samples[finished]
        for transaction_id, transaction in active.items():
            reading = transaction.last_meter_value
            if reading is None:
                continue
            kept = self._samples.setdefault(
                transaction_id, deque(maxlen=self._thresholds.frozen_samples)
            )
            if not kept or kept[-1].at != reading.timestamp:
                kept.append(
                    Sample(reading.timestamp, energy_register_wh(reading), power_w(reading))
                )

    def _note_cleared(self) -> None:
        for incident in self._log.incidents():
            if incident.status != Status.OPEN and incident.key not in self._present:
                self._cleared.add(incident.id)
