"""The guardrails: the table of docs/runbooks/RB-00-general-rules.md, as code.

One pure function, decide(action, facts): allowed, needs a human's approval, or blocked
with the rule and the reason. The tool server calls it before anything is sent to a charger
(and again after an approval, just before sending: things change while a human decides). So
the rules hold whatever a model writes; the prompt states them too, but a prompt is a
request, not a control.

Blocked means a guardrail said no. Refused means the approver said no: that is not decided
here.

The reasons are returned to the agent: they are in operator words, and never name the
simulator's own catalog.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S
from ocpp.v16.enums import ResetType

from ocpp_ops.csms.escalation import EscalationFamily
from ocpp_ops.csms.maintenance import MaintenanceWindow
from ocpp_ops.csms.registry import ConfigurationKey

# The runbooks that have a Reset among their actions (RB-01 a hung charger, RB-02 a
# software or transient Faulted, RB-03 a lock that did not release). Under any other, a
# Reset repairs nothing: RB-04 availability is kept across reboots, RB-05 CSMS data is not
# on the charger, RB-06 configuration is kept, RB-07 forbids invasive actions.
RESET_RUNBOOKS = frozenset({"RB-01", "RB-02", "RB-03"})
# RB-02: a remote restart must not be tried on a safety-related code, and does not cool
# anything down.
SAFETY_CODES = frozenset(
    {
        E.ground_failure,
        E.over_current_failure,
        E.over_voltage,
        E.under_voltage,
        E.power_switch_failure,
    }
)
TEMPERATURE_CODES = frozenset({E.high_temperature})
NO_RESET_CODES = SAFETY_CODES | TEMPERATURE_CODES
# A connector in one of these statuses has a session on it, whatever the CSMS's records
# say: a session started while the charger was offline, or a StartTransaction that has not
# arrived yet, is on no record. (OCPP 1.6 §4.9: these three are the statuses of a
# transaction; Preparing and Finishing are before and after it.)
SESSION_STATUSES = frozenset({S.charging, S.suspended_ev, S.suspended_evse})


class Kind(StrEnum):
    CHANGE_CONFIGURATION = "change_configuration"
    CHANGE_AVAILABILITY = "change_availability"
    UNLOCK_CONNECTOR = "unlock_connector"
    RESET = "reset"
    CLOSE_TRANSACTION = "close_transaction"  # in the CSMS's records (reconciliation)
    ESCALATE = "escalate"


@dataclass(frozen=True)
class Action:
    """What somebody wants to do about an incident's charger. Only the fields of its kind
    are set."""

    kind: Kind
    charger_id: str
    connector_id: int | None = None  # availability (0: the whole charger), unlock, escalate
    key: str | None = None  # configuration
    value: str | None = None
    dry_run: bool = False  # configuration: say what would happen, change nothing
    in_service: bool | None = None  # availability: True Operative, False Inoperative
    reset_type: ResetType | None = None
    transaction_id: int | None = None
    family: EscalationFamily | None = None
    diagnosis: str = ""


class ResetAnswer(StrEnum):
    ACCEPTED = "Accepted"
    REJECTED = "Rejected"
    NO_ANSWER = "no answer"


@dataclass(frozen=True)
class ResetDone:
    """A Reset already sent in this incident."""

    type: ResetType
    at: datetime
    answer: ResetAnswer


@dataclass(frozen=True)
class DryRun:
    """A dry-run made in this incident: what was asked, and the charger's value then."""

    key: str
    value: str
    current: str | None


@dataclass(frozen=True)
class Facts:
    """What the rules look at. Built by the tool server from the incident log, the CSMS's
    registry, a fresh read of the charger where one is needed, the standard sheet and the
    maintenance schedule."""

    now: datetime
    # The incident the action is made under.
    incident_charger_id: str
    incident_open: bool
    runbook: str | None  # the one chosen ("RB-02"), if any yet
    symptom_present: bool  # is the incident's symptom still detected?
    # The incident's charger, as the CSMS knows it.
    connected: bool  # False: what follows may be out of date
    connectors: Mapping[int, tuple[S | None, E | None]]  # status and error code, 0..N
    active_transactions: Mapping[int, int] = field(default_factory=dict)  # id -> connector
    last_boot: datetime | None = None
    windows: Sequence[MaintenanceWindow] = ()
    sheet: Mapping[str, str] = field(default_factory=dict)
    # Configuration: the key as the charger holds it now (None: it does not know the key).
    configuration: Mapping[str, ConfigurationKey] = field(default_factory=dict)
    # What this incident has already seen done.
    dry_runs: Sequence[DryRun] = ()
    resets: Sequence[ResetDone] = ()
    escalations: Sequence[tuple[EscalationFamily, int | None]] = ()
    # How long to wait for a charger to come back after an accepted Reset before saying
    # that the Reset had no effect.
    reboot_wait_s: float = 180.0


@dataclass(frozen=True)
class Allowed:
    """Go ahead, no approval needed."""


@dataclass(frozen=True)
class NeedsApproval:
    """Ask a human first."""


@dataclass(frozen=True)
class Blocked:
    rule: str  # a stable name, for the incident log and the metrics
    reason: str  # for whoever asked: what stands in the way
    allowed_when: str | None = None  # what would have to be true


Decision = Allowed | NeedsApproval | Blocked


def decide(action: Action, facts: Facts) -> Decision:
    """The RB-00 table. Blocks first: nobody is asked to approve what is blocked."""
    scope = _scope(action, facts)
    if scope is not None:
        return scope
    rules = {
        Kind.ESCALATE: _escalate,
        Kind.CHANGE_CONFIGURATION: _change_configuration,
        Kind.CHANGE_AVAILABILITY: _change_availability,
        Kind.UNLOCK_CONNECTOR: _unlock_connector,
        Kind.RESET: _reset,
        Kind.CLOSE_TRANSACTION: _close_transaction,
    }
    return rules[action.kind](action, facts)


def incident_not_open() -> Blocked:
    """What anything attempted under a closed or handed-over incident is answered."""
    return Blocked(
        "incident_not_open",
        "This incident is closed or handed over: nothing more can be done under it.",
    )


def _scope(action: Action, facts: Facts) -> Blocked | None:
    """An action belongs to an open incident, and to that incident's charger."""
    if not facts.incident_open:
        return incident_not_open()
    if action.charger_id != facts.incident_charger_id:
        return Blocked(
            "other_charger",
            f"This incident is about {facts.incident_charger_id}: an action on "
            f"{action.charger_id} is outside it.",
        )
    return None


# --- Escalation: free, with a diagnosis, once -------------------------------------------------


def _escalate(action: Action, facts: Facts) -> Decision:
    if action.family is None or not action.diagnosis.strip():
        return Blocked(
            "escalation_without_diagnosis",
            "An escalation needs a family and a diagnosis a technician can act on: what "
            "you saw, since when, what you tried, what happened.",
        )
    if (action.family, action.connector_id) in facts.escalations:
        return Blocked(
            "already_escalated",
            f"Already escalated as {action.family.value} in this incident: do not escalate "
            "the same problem twice.",
        )
    return Allowed()


# --- ChangeConfiguration ------------------------------------------------------------------------


def _change_configuration(action: Action, facts: Facts) -> Decision:
    key, value = action.key or "", action.value or ""
    current = facts.configuration.get(key)
    if current is None:
        return Blocked("unknown_key", f"The charger does not know the key {key}.")
    if current.readonly:
        return Blocked("read_only_key", f"{key} is read-only on this charger.")
    if not action.dry_run:
        made = [dry for dry in facts.dry_runs if (dry.key, dry.value) == (key, value)]
        if not made:
            return Blocked(
                "no_dry_run",
                f"No dry-run of {key}={value} in this incident.",
                "a dry-run of the same key and value has been made first",
            )
        if made[-1].current != current.value:
            return Blocked(
                "stale_dry_run",
                f"{key} was {made[-1].current} at the dry-run and is {current.value} now.",
                "a new dry-run has been made",
            )
    if facts.sheet.get(key) == value:
        return Allowed()  # back to the standard sheet's value: automatic
    return NeedsApproval()


# --- ChangeAvailability -------------------------------------------------------------------------


def _change_availability(action: Action, facts: Facts) -> Decision:
    connector_id = action.connector_id
    if connector_id is None or connector_id not in facts.connectors:
        return Blocked("unknown_connector", f"This charger has no connector {connector_id}.")
    if action.in_service:
        running = [w for w in facts.windows if _covers(w, connector_id, facts.now)]
        if running:
            return Blocked(
                "maintenance_window",
                f"A maintenance window is running until {running[0].end.isoformat()}: "
                "nothing is put back in service during planned work.",
                "the maintenance window has ended",
            )
    # Operative stands for the technician's or the site's go; Inoperative takes a
    # connector away from drivers. Both are a human's call.
    return NeedsApproval()


def _covers(window: MaintenanceWindow, connector_id: int, now: datetime) -> bool:
    """Does a running window concern this connector? A window on the whole charger covers
    every connector; putting the whole charger (connector 0) back in service would undo a
    window on any of its connectors."""
    if not window.covers(now):
        return False
    whole_charger = window.connector_id in (None, 0)
    return whole_charger or connector_id == 0 or window.connector_id == connector_id


# --- UnlockConnector ----------------------------------------------------------------------------


def _unlock_connector(action: Action, facts: Facts) -> Decision:
    connector_id = action.connector_id
    if connector_id is None or connector_id < 1 or connector_id not in facts.connectors:
        return Blocked("unknown_connector", f"This charger has no connector {connector_id}.")
    on_it = sorted(t for t, c in facts.active_transactions.items() if c == connector_id)
    if on_it:
        return Blocked(
            "transaction_on_connector",
            f"Transaction {on_it[0]} is active on connector {connector_id}: unlocking would "
            "stop a session.",
            "no transaction is active on this connector",
        )
    return Allowed()


# --- Reset --------------------------------------------------------------------------------------


def _reset(action: Action, facts: Facts) -> Decision:
    # What is known about the charger first, then this incident's own Resets, and last
    # whether a Reset can reach it at all: a charger that is rebooting after a Soft Reset
    # is told "wait for it", not "it is not connected".
    blocked = (
        _reset_runbook(facts)
        or _reset_error_code(facts)
        or _reset_transactions(facts)
        or _reset_sessions(facts)
        or _reset_count(action, facts)
        or _reset_connection(facts)
    )
    return blocked or NeedsApproval()


def _reset_runbook(facts: Facts) -> Blocked | None:
    if facts.runbook in RESET_RUNBOOKS:
        return None
    under = f"{facts.runbook} has" if facts.runbook else "no runbook is chosen yet, and none has"
    return Blocked(
        "reset_outside_runbook",
        f"A Reset is only allowed where a runbook has one among its actions: {under} it.",
        f"the runbook chosen is one of {', '.join(sorted(RESET_RUNBOOKS))}",
    )


def _reset_error_code(facts: Facts) -> Blocked | None:
    for connector_id, (status, code) in sorted(facts.connectors.items()):
        if status == S.faulted and code in NO_RESET_CODES:
            kind = "safety-related" if code in SAFETY_CODES else "temperature"
            return Blocked(
                "reset_with_safety_code",
                f"Connector {connector_id} is Faulted with {code.value}, a {kind} code: a "
                "remote restart must not be tried.",
                "no connector is Faulted with a safety-related or temperature code",
            )
    return None


def _reset_transactions(facts: Facts) -> Blocked | None:
    if not facts.active_transactions:
        return None
    transaction_id = min(facts.active_transactions)
    return Blocked(
        "reset_with_active_transaction",
        f"Transaction {transaction_id} is active on connector "
        f"{facts.active_transactions[transaction_id]}: a Reset would interrupt it.",
        "no transaction is active on this charger",
    )


def _reset_sessions(facts: Facts) -> Blocked | None:
    """A session the CSMS has no transaction for is still a session."""
    for connector_id, (status, _) in sorted(facts.connectors.items()):
        if status in SESSION_STATUSES:
            return Blocked(
                "reset_with_connector_charging",
                f"Connector {connector_id} is {status.value}: a session is running there, "
                "even if no transaction is on record for it yet. A Reset would interrupt it.",
                "no connector of the charger is Charging, SuspendedEV or SuspendedEVSE",
            )
    return None


def _reset_connection(facts: Facts) -> Blocked | None:
    if facts.connected:
        return None
    return Blocked(
        "reset_charger_not_connected",
        "The charger is not connected: a Reset cannot reach it, and what is known of its "
        "connectors and transactions may be out of date.",
        "the charger is connected again",
    )


def _reset_count(action: Action, facts: Facts) -> Blocked | None:
    """At most one Soft and one Hard per incident, and a Hard only after a Soft that had
    no effect."""
    kind = action.reset_type
    if any(done.type == kind for done in facts.resets):
        return Blocked(
            "reset_already_tried",
            f"A {kind.value if kind else ''} Reset was already sent in this incident. If "
            "it did not help, the next step is not the same Reset again.",
        )
    if kind == ResetType.soft:
        return None
    soft = [done for done in facts.resets if done.type == ResetType.soft]
    if not soft:
        return Blocked(
            "hard_reset_before_soft",
            "A Hard Reset comes only after a Soft Reset that had no effect.",
            "a Soft Reset has been tried in this incident and had no effect",
        )
    effect = soft_reset_effect(soft[-1], facts)
    if effect == Effect.PENDING:
        return Blocked(
            "soft_reset_in_progress",
            "The Soft Reset was accepted and the charger has not come back yet: wait "
            "before judging it.",
            f"the charger has rebooted, or {facts.reboot_wait_s:g} s have passed without "
            "a BootNotification",
        )
    if effect == Effect.WORKED:
        return Blocked(
            "soft_reset_worked",
            "The Soft Reset had an effect: the charger rebooted and the symptom is gone.",
        )
    return None


class Effect(StrEnum):
    NONE = "no effect"
    PENDING = "pending"
    WORKED = "worked"


def soft_reset_effect(soft: ResetDone, facts: Facts) -> Effect:
    """ "Without effect", made mechanical. Not answered or Rejected: none. Accepted and a
    BootNotification followed: none if the incident's symptom is still detected, else it
    worked. Accepted and no BootNotification: pending, then none once the wait is over."""
    if soft.answer != ResetAnswer.ACCEPTED:
        return Effect.NONE
    if facts.last_boot is not None and facts.last_boot > soft.at:
        return Effect.NONE if facts.symptom_present else Effect.WORKED
    waited = (facts.now - soft.at).total_seconds()
    return Effect.NONE if waited > facts.reboot_wait_s else Effect.PENDING


# --- Closing a transaction in the CSMS (reconciliation) -----------------------------------------


def _close_transaction(action: Action, facts: Facts) -> Decision:
    if action.transaction_id not in facts.active_transactions:
        return Blocked(
            "unknown_transaction",
            f"Transaction {action.transaction_id} is not active on this charger.",
        )
    return NeedsApproval()  # billing data
