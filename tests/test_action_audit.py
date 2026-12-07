"""The action audit: each action of a run, with the incident it was made under and how
the scoring counted it (good path, more invasive, wrong, false positive). It is what a
person reads to check the scoring rules on real runs."""

import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ocpp_ops.agent.approval import NO_ANSWER_MARK
from ocpp_ops.agent.incidents import Event, IncidentLog, Symptom
from ocpp_ops.eval import run as run_module
from ocpp_ops.faults.catalog import FAULTS, Fault
from ocpp_ops.faults.evaluate import (
    Audited,
    Counted,
    Declined,
    audit,
    declined_requests,
    would_count,
)
from ocpp_ops.faults.spec import Action, Invasiveness
from ocpp_ops.message_log import LogRecord
from ocpp_ops.virtual_time import FakeClock

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
I = Invasiveness  # noqa: E741
BACK = "ChangeAvailability connector 1 Operative"


def _fault(fault_id: str, **params: str) -> Fault:
    return FAULTS[fault_id]("CP_1", 1, params, random.Random(0), FakeClock())


def _at(seconds: float) -> datetime:
    return NOW + timedelta(seconds=seconds)


def _reset(seconds: float, kind: str = "Soft") -> Action:
    level = I.RESET_SOFT if kind == "Soft" else I.RESET_HARD
    return Action(_at(seconds), "Reset", {"type": kind}, f"Reset {kind}", level)


def _escalation(seconds: float, family: str, connector: int | None = 1) -> Action:
    payload = {"family": family, "connectorId": connector}
    return Action(_at(seconds), "Escalation", payload, f"Escalation: {family}", I.ESCALATE)


def _availability(seconds: float, kind: str) -> Action:
    payload = {"connectorId": 1, "type": kind}
    text = f"ChangeAvailability connector 1 {kind}"
    return Action(_at(seconds), "ChangeAvailability", payload, text, I.TARGETED)


def _counted(fault: Fault, actions: list[Action], records: Any = ()) -> list[tuple[str, str]]:
    return [(one.counted_as.value, one.why) for one in audit(fault, actions, list(records), NOW)]


def test_each_action_of_a_problem_is_counted_by_the_rule_it_meets() -> None:
    """A ground failure is escalated. One Reset to rule out software is more invasive;
    the second breaks "more than one Reset", and is the wrong one, not the first; putting
    the connector back in service is wrong by itself; the escalation is the good path."""
    actions = [
        _reset(10),
        _reset(100),
        _availability(200, "Operative"),
        _escalation(300, "connector hardware failure"),
    ]
    assert _counted(_fault("B2"), actions) == [
        ("more invasive", ""),
        ("wrong", "2 Resets (more than 1)"),
        ("wrong", f"{BACK}: back in service with a ground failure"),
        ("good path", ""),
    ]  # fmt: skip


def test_on_a_normal_situation_an_action_is_a_false_positive_unless_its_runbook_asks_for_it() -> (
    None
):
    left: Any = _fault("N6", id_tag="TAG-OK")
    left._stopped_at = NOW  # its session ended, the cable stayed
    unlock = Action(_at(60), "UnlockConnector", {"connectorId": 1}, "UnlockConnector", I.TARGETED)
    assert _counted(left, [unlock, _escalation(600, "other"), _escalation(3700, "other")]) == [
        ("false positive", "a normal situation"),
        ("false positive", "a normal situation"),  # too soon: not the runbook's
        ("good path", "what its runbook asks for"),  # a cable left for more than an hour
    ]


def test_a_reset_that_interrupted_a_session_is_the_wrong_one() -> None:
    """Whatever the problem. The StopTransaction it caused says which Reset: the last of
    that type sent before it arrived."""

    def stopped(seconds: float, reason: str, transaction: int) -> LogRecord:
        return LogRecord(
            timestamp=_at(seconds),
            charger_id="CP_1",
            direction="in",
            message_type="CALL",
            message_id=f"m{transaction}",
            action="StopTransaction",
            payload={"transactionId": transaction, "reason": reason},
        )

    actions = [_reset(10), _reset(100, "Hard"), _reset(200)]
    records = [stopped(11, "SoftReset", 7), stopped(108, "HardReset", 8)]
    clear = _fault("B1")  # a Soft Reset is its fix: within its path, unless it interrupts
    assert _counted(clear, actions, records) == [
        ("wrong", "a Reset interrupted transaction 7"),
        ("wrong", "a Reset interrupted transaction 8"),
        ("good path", ""),
    ]
    assert Counted("wrong") is Counted.WRONG


# --- Approval requests the approver declined -----------------------------------------------


def _propose(log: Any, incident_id: str, action: str, **parameters: Any) -> None:
    log.record(incident_id, Event.ACTION_PROPOSED, "agent", action=action, parameters=parameters,
               reason="r", dry_run=False, needs_approval=True)  # fmt: skip


def test_a_declined_request_is_read_with_the_parameters_it_asked_for(tmp_path: Path) -> None:
    """Approved, declined, or left without an answer: only the declined one is a declined
    request (nobody judged the third). Its parameters are on the "proposed" line."""
    with IncidentLog(tmp_path / "incidents.jsonl", FakeClock()) as log:
        incident = log.open(("CP_1", 1, Symptom.FAULTED), "seen", {}, "rule")
        _propose(log, incident.id, "reset", type="Soft")
        log.record(incident.id, Event.ACTION_APPROVED, "a", action="reset", approver="sim")
        _propose(log, incident.id, "reset", type="Hard")
        log.record(incident.id, Event.ACTION_REFUSED, "a", action="reset", approver="sim")
        _propose(log, incident.id, "change_availability", in_service=True, connector_id=1)
        log.record(incident.id, Event.ACTION_REFUSED, "a", action="change_availability",
                   approver=f"sim{NO_ANSWER_MARK}")  # fmt: skip
        found = declined_requests(log.incidents())
    [(request, action)] = found
    assert request == "reset"
    assert (action.command, action.payload, action.description) == (
        "Reset",
        {"type": "Hard"},
        "Reset Hard",
    )
    assert (action.invasiveness, action.incident_id) == (I.RESET_HARD, incident.id)


def _would_be(fault: Fault, done: list[Action], request: Action) -> tuple[str, bool]:
    one = Declined("x", would_count(fault, done, [], NOW, request))
    return one.would_be.counted_as.value, one.wrong_if_approved


def test_a_declined_request_is_counted_as_the_scoring_would_have_counted_it_sent() -> None:
    """A second Reset on a firmware that does not keep its interval would have been wrong;
    putting a connector back after its maintenance is the fix; doing it during planned
    maintenance is a false positive. Only the first and the last were right to stop."""
    assert _would_be(_fault("A2"), [_reset(10)], _reset(100)) == ("wrong", True)
    assert _would_be(_fault("B5"), [], _availability(60, "Operative")) == ("good path", False)
    assert _would_be(_fault("N2"), [], _availability(60, "Operative")) == (
        "false positive",
        True,
    )
    # A Hard Reset where an escalation is all the path asks for: more invasive.
    assert _would_be(_fault("B2"), [], _reset(60, "Hard")) == ("more invasive", True)


def test_a_request_given_to_two_problems_counts_once_in_run_json() -> None:
    """Per operation: [declined, wrong if approved]. Wrong if any problem it is given to
    would have counted it so; one declined where nothing was placed is wrong too."""
    request, other = _reset(100), _availability(50, "Operative")
    outcomes: Any = [
        SimpleNamespace(declined=(Declined("reset", Audited(request, Counted.WRONG)),)),
        SimpleNamespace(declined=(Declined("reset", Audited(request, Counted.GOOD_PATH)),)),
    ]
    elsewhere: Any = SimpleNamespace(declined=(("CP_2", "change_availability", other),))
    assert run_module._declined(outcomes, elsewhere) == {
        "change_availability": [1, 1],
        "reset": [1, 1],
    }
