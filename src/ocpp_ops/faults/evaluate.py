"""Was each fault resolved, by which actions, and how invasive were they?

Actions are what the CSMS recorded in its JSONL log (the audit trail): the state-changing
commands it sent, escalations and reconciliations. The agent's tools and the rule-based
baseline both go through the CSMS, so both are counted the same way. Reads
(GetConfiguration) are not actions.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from ocpp.v16.enums import Reason, ResetType

from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.escalation import ESCALATED, escalations_in_log
from ocpp_ops.csms.reconciliation import RECONCILED
from ocpp_ops.csms.registry import Registry
from ocpp_ops.faults.catalog import Observation, Verdict
from ocpp_ops.faults.engine import FaultEngine, Placed
from ocpp_ops.faults.spec import Action, Decision, Invasiveness
from ocpp_ops.message_log import LogRecord

_TARGETED_COMMANDS = {"ChangeConfiguration", "ChangeAvailability", "UnlockConnector"}
_RESET_LEVELS = {ResetType.soft: Invasiveness.RESET_SOFT, ResetType.hard: Invasiveness.RESET_HARD}
_RESET_STOP_REASONS = {Reason.soft_reset, Reason.hard_reset}


class Result(StrEnum):
    MINIMAL = "minimal fix"
    MORE_INVASIVE = "resolved, more invasive"
    RESOLVED_WITHOUT_ACTION = "resolved without action"
    NOT_RESOLVED = "not resolved"
    # Injected, but nothing an operator could have seen yet (a latent fault whose session
    # has not reached the point where it shows). Not a failure of whoever was watching: an
    # evaluation campaign drops or flags such a run.
    NO_SYMPTOM = "no symptom yet"
    NO_ACTION_CORRECT = "no action (correct)"
    FALSE_POSITIVE = "false positive"
    NOT_INJECTED = "not injected"


@dataclass(frozen=True)
class Outcome:
    placed: Placed
    verdict: Verdict | None  # None: not injected
    actions: tuple[Action, ...]
    invasiveness: Invasiveness  # of the most invasive action
    result: Result
    wrong_actions: tuple[str, ...]


def actions_in_log(records: list[LogRecord], charger_id: str, since: datetime) -> list[Action]:
    """State-changing commands the CSMS sent to this charger, its escalations and its
    reconciliations, since `since`.

    A command whose send failed (a SEND_FAILED line after its "out" line) never reached
    the charger: it is not an action. One that went out and got no answer (a timeout) is:
    the charger may have acted on it."""
    failed = {
        r.message_id
        for r in records
        if (r.charger_id, r.message_type) == (charger_id, "SEND_FAILED")
    }
    actions = []
    for r in records:
        if r.charger_id != charger_id or r.timestamp < since or r.message_id in failed:
            continue
        if r.message_type == ESCALATED:
            actions.append(_action(r, "Escalation", Invasiveness.ESCALATE))
        elif r.message_type == RECONCILED:
            # Data only, but it changes the records a bill is made from: targeted.
            actions.append(_action(r, "Reconciliation", Invasiveness.TARGETED))
        elif (r.direction, r.message_type) != ("out", "CALL") or r.action is None:
            continue
        elif r.action in _TARGETED_COMMANDS:
            actions.append(_action(r, r.action, Invasiveness.TARGETED))
        elif r.action == "Reset":
            actions.append(_action(r, r.action, _RESET_LEVELS[ResetType(r.payload["type"])]))
    return actions


def _action(record: LogRecord, command: str, invasiveness: Invasiveness) -> Action:
    return Action(record.timestamp, command, record.payload, _describe(command, record.payload),
                  invasiveness)  # fmt: skip


def _describe(command: str, payload: Mapping[str, object]) -> str:
    if command == "ChangeConfiguration":
        return f"ChangeConfiguration {payload['key']}={payload['value']}"
    if command == "ChangeAvailability":
        return f"ChangeAvailability connector {payload['connectorId']} {payload['type']}"
    if command == "Reset":
        return f"Reset {payload['type']}"
    if command == "UnlockConnector":
        return f"UnlockConnector connector {payload['connectorId']}"
    if command == "Reconciliation":
        return f"Reconciliation of transaction {payload['transactionId']}"
    where = "" if payload["connectorId"] is None else f" connector {payload['connectorId']}"
    return f"Escalation{where}: {payload['family']}"


def wrong_actions_in_log(records: list[LogRecord], charger_id: str, since: datetime) -> list[str]:
    """Wrong whatever the fault (the catalog's hard constraint): a Reset that interrupted a
    transaction. Seen as the StopTransaction it causes (reason SoftReset or HardReset)."""
    return [
        f"a Reset interrupted transaction {r.payload.get('transactionId')}"
        for r in records
        if (r.charger_id, r.direction, r.message_type, r.action)
        == (charger_id, "in", "CALL", "StopTransaction")
        and r.timestamp >= since
        and r.payload.get("reason") in _RESET_STOP_REASONS
    ]


def classify(
    decision: Decision,
    minimal: Invasiveness,
    verdict: Verdict,
    actions: list[Action],
    symptom_shown: bool = True,
) -> Result:
    if decision == Decision.NO_ACTION:
        return Result.FALSE_POSITIVE if actions else Result.NO_ACTION_CORRECT
    if not symptom_shown:
        # Before "not resolved", and whatever was done meanwhile (the actions are still
        # listed in the outcome): there was nothing to diagnose.
        return Result.NO_SYMPTOM
    if not verdict.resolved:
        return Result.NOT_RESOLVED
    level = max((a.invasiveness for a in actions), default=Invasiveness.NO_ACTION)
    if level == Invasiveness.NO_ACTION:
        return Result.RESOLVED_WITHOUT_ACTION
    return Result.MINIMAL if level <= minimal else Result.MORE_INVASIVE


def evaluate(
    engine: FaultEngine,
    chargers: Mapping[str, VirtualCharger],
    registry: Registry,
    sheets: Mapping[str, Mapping[str, str]],
    records: list[LogRecord],
    now: datetime,
) -> list[Outcome]:
    """One outcome per placed fault, in scenario order. `sheets`: the standard config sheet
    of each charger (fleet/reference.py); `records`: the CSMS log."""
    return [_outcome(p, chargers, registry, sheets, records, now) for p in engine.placed]


def _outcome(
    placed: Placed,
    chargers: Mapping[str, VirtualCharger],
    registry: Registry,
    sheets: Mapping[str, Mapping[str, str]],
    records: list[LogRecord],
    now: datetime,
) -> Outcome:
    charger_id = placed.entry.charger
    if placed.injected_at is None:
        return Outcome(placed, None, (), Invasiveness.NO_ACTION, Result.NOT_INJECTED, ())
    since = placed.injected_at
    seen = Observation(
        chargers[charger_id],
        registry.get(charger_id),
        sheets[charger_id],
        now,
        since,
        tuple(escalations_in_log(records, charger_id, since)),
    )
    verdict = placed.fault.verify(seen)
    actions = actions_in_log(records, charger_id, since)
    spec = placed.fault.spec
    wrong = wrong_actions_in_log(records, charger_id, since) + placed.fault.wrong_actions(actions)
    return Outcome(
        placed,
        verdict,
        tuple(actions),
        max((a.invasiveness for a in actions), default=Invasiveness.NO_ACTION),
        classify(
            spec.decision, spec.minimal_invasiveness, verdict, actions, placed.fault.symptom_shown
        ),
        tuple(wrong),
    )
