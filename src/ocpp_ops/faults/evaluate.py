"""Was each fault resolved, by which actions, and how invasive were they?

Actions are the state-changing commands the CSMS sent, read from its JSONL log (the audit
trail): the agent's tools and the rule-based baseline both go through the CSMS, so both are
counted the same way. Reads (GetConfiguration) are not actions.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from ocpp.v16.enums import Reason, ResetType

from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.registry import Registry
from ocpp_ops.faults.catalog import Observation, Verdict
from ocpp_ops.faults.engine import FaultEngine, Placed
from ocpp_ops.faults.spec import Decision, Invasiveness
from ocpp_ops.message_log import LogRecord

_TARGETED_COMMANDS = {"ChangeConfiguration", "ChangeAvailability"}
_RESET_LEVELS = {ResetType.soft: Invasiveness.RESET_SOFT, ResetType.hard: Invasiveness.RESET_HARD}
_RESET_STOP_REASONS = {Reason.soft_reset, Reason.hard_reset}


@dataclass(frozen=True)
class Action:
    at: datetime  # by the CSMS clock
    description: str  # e.g. "Reset Soft", "ChangeConfiguration HeartbeatInterval=30"
    invasiveness: Invasiveness


class Result(StrEnum):
    MINIMAL = "minimal fix"
    MORE_INVASIVE = "resolved, more invasive"
    RESOLVED_WITHOUT_ACTION = "resolved without action"
    NOT_RESOLVED = "not resolved"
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
    """State-changing commands the CSMS sent to this charger since `since`."""
    actions = []
    for r in records:
        if (r.charger_id, r.direction, r.message_type) != (charger_id, "out", "CALL"):
            continue
        if r.timestamp < since:
            continue
        if r.action in _TARGETED_COMMANDS:
            actions.append(Action(r.timestamp, _describe(r), Invasiveness.TARGETED))
        elif r.action == "Reset":
            reset_type = ResetType(r.payload["type"])
            actions.append(Action(r.timestamp, f"Reset {reset_type}", _RESET_LEVELS[reset_type]))
    return actions


def _describe(record: LogRecord) -> str:
    payload = record.payload
    if record.action == "ChangeConfiguration":
        return f"ChangeConfiguration {payload['key']}={payload['value']}"
    return f"ChangeAvailability connector {payload['connectorId']} {payload['type']}"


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
    decision: Decision, minimal: Invasiveness, verdict: Verdict, actions: list[Action]
) -> Result:
    if decision == Decision.NO_ACTION:
        return Result.FALSE_POSITIVE if actions else Result.NO_ACTION_CORRECT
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
    seen = Observation(
        chargers[charger_id], registry.get(charger_id), sheets[charger_id], now, placed.injected_at
    )
    verdict = placed.fault.verify(seen)
    actions = actions_in_log(records, charger_id, placed.injected_at)
    spec = placed.fault.spec
    return Outcome(
        placed,
        verdict,
        tuple(actions),
        max((a.invasiveness for a in actions), default=Invasiveness.NO_ACTION),
        classify(spec.decision, spec.minimal_invasiveness, verdict, actions),
        tuple(wrong_actions_in_log(records, charger_id, placed.injected_at)),
    )
