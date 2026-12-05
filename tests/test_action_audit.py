"""The action audit: each action of a run, with the incident it was made under and how
the scoring counted it (good path, more invasive, wrong, false positive). It is what a
person reads to check the scoring rules on real runs."""

import random
from datetime import UTC, datetime, timedelta
from typing import Any

from ocpp_ops.faults.catalog import FAULTS, Fault
from ocpp_ops.faults.evaluate import Counted, audit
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
