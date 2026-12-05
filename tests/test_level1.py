"""The level-1 script (ocpp_ops/level1): its handover rules, RB-01 row by row against a
stand-in for the tools, then whole runs against the simulator."""

import ast
import json
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from fakes import HEARTBEAT_INTERVAL, TEST_AUTHORIZATION
from ocpp_ops.agent.incidents import (
    Closure,
    EscalationCause,
    Incident,
    IncidentLog,
    Status,
    Symptom,
)
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.eval.run import run_scenario
from ocpp_ops.faults.scenario import load_scenario
from ocpp_ops.level1.runbooks import RUNBOOKS
from ocpp_ops.level1.script import ACTOR, Level1
from ocpp_ops.virtual_time import FakeClock

SRC = Path(__file__).parent.parent / "src" / "ocpp_ops"
DOCS = Path(__file__).parent.parent / "docs" / "runbooks"
INTERVAL = 30  # the standard sheet's HeartbeatInterval in the stand-in's views


# --- A stand-in for the tools -------------------------------------------------------------


def _next(answers: list[Any]) -> Any:
    """The next prepared answer; the last one again once the others are used."""
    return answers.pop(0) if len(answers) > 1 else answers[0]


class Tools:
    """What the script calls on Operations, answered from what a test prepared. It keeps
    the calls that matter (not the reads) and closes or escalates in the real incident log."""

    actor = ACTOR

    def __init__(self, log: IncidentLog, clock: FakeClock) -> None:
        self._log, self._clock = log, clock
        self.chargers: list[dict[str, Any]] = []  # get_charger answers, in order
        self.keys: list[dict[str, Any] | None] = []  # get_configuration: None = no answer
        self.statuses: list[list[tuple[str, str]]] = [[]]  # get_messages: (status, code)
        self.resets: list[dict[str, Any]] = []  # reset_charger answers, in order
        self.unlocks: list[str] = []  # unlock_connector answers
        self.availability: list[dict[str, Any]] = []  # change_availability answers
        self.sessions: list[list[dict[str, Any]]] = [[]]  # get_transactions: the active ones
        self.windows: list[dict[str, Any]] = []  # get_maintenance_schedule
        self.reconnects = 0  # CONNECTED lines in the message log
        self.other_incidents: list[dict[str, Any]] = []  # besides the one in hand
        self.my_steps: list[str] = []  # already on the record of the one in hand
        self.calls: list[str] = []
        self.usage_of: Any = None

    async def get_charger(self, incident_id: str, charger_id: str) -> dict[str, Any]:
        return _next(self.chargers)

    async def get_configuration(
        self, incident_id: str, charger_id: str, keys: Sequence[str]
    ) -> dict[str, Any]:
        held = _next(self.keys)
        if held is None:
            return {"outcome": "no_answer", "reason": "no answer within 30 s"}
        return {"charger": charger_id, "unknown_keys": [], "keys": [held]}

    async def get_messages(
        self, incident_id: str, charger_id: str, types: Sequence[str] = (), **_: Any
    ) -> dict[str, Any]:
        """One StatusNotification a minute, the last one a minute ago."""
        if list(types) == ["CONNECTED"]:
            return {"messages": [{"type": "CONNECTED"}] * self.reconnects}
        sequence = _next(self.statuses)
        start = self._clock() - timedelta(minutes=len(sequence))
        return {
            "messages": [
                {
                    "at": (start + timedelta(minutes=n)).isoformat(),
                    "type": "CALL",
                    "payload": {"status": status, "errorCode": code},
                }
                for n, (status, code) in enumerate(sequence)
            ]
        }

    async def get_incident_history(self, incident_id: str, charger_id: str) -> dict[str, Any]:
        connector = self._log.get(incident_id).connector_id
        mine = {
            "incident": incident_id,
            "connector": connector,
            "symptom": self._log.get(incident_id).symptom.value,
            "status": "open",
            "steps": self.my_steps,
        }
        return {"incidents": [*self.other_incidents, mine]}

    async def get_transactions(
        self, incident_id: str, charger_id: str, connector_id: int | None = None
    ) -> dict[str, Any]:
        return {"charger": charger_id, "active": list(_next(self.sessions)), "finished": []}

    async def get_maintenance_schedule(self, incident_id: str, charger_id: str) -> dict[str, Any]:
        return {"charger": charger_id, "windows": self.windows}

    async def change_availability(
        self, incident_id: str, charger_id: str, connector_id: int, in_service: bool, reason: str
    ) -> dict[str, Any]:
        self.calls.append(f"{'in' if in_service else 'out of'} service {connector_id}")
        return self.availability.pop(0)

    async def close_transaction(
        self, incident_id: str, charger_id: str, transaction_id: int, reason: str
    ) -> dict[str, Any]:
        self.calls.append(f"close transaction {transaction_id}")
        return {"outcome": "applied", "answer": "closed at 1200 Wh (estimated)"}

    async def choose_runbook(self, incident_id: str, runbook: str, reason: str) -> dict[str, Any]:
        self.calls.append(f"runbook {runbook}")
        return {"outcome": "recorded"}

    async def wait(self, incident_id: str, seconds: float, reason: str) -> dict[str, Any]:
        self._clock.advance(seconds)
        self.calls.append(f"wait {seconds:g}")
        return {"waited_s": seconds}

    async def change_configuration(
        self, incident_id: str, charger_id: str, key: str, value: str, reason: str, dry_run: bool
    ) -> dict[str, Any]:
        self.calls.append(f"{'dry-run' if dry_run else 'change'} {key}={value}")
        return {"outcome": "dry_run"} if dry_run else {"outcome": "applied", "answer": "Accepted"}

    async def reset_charger(
        self, incident_id: str, charger_id: str, kind: str, reason: str
    ) -> dict[str, Any]:
        self.calls.append(f"reset {kind}")
        return self.resets.pop(0)

    async def unlock_connector(
        self, incident_id: str, charger_id: str, connector_id: int, reason: str
    ) -> dict[str, Any]:
        self.calls.append(f"unlock {connector_id}")
        return {"outcome": "applied", "answer": self.unlocks.pop(0)}

    async def escalate(
        self,
        incident_id: str,
        charger_id: str,
        family: str,
        diagnosis: str,
        connector_id: int | None = None,
    ) -> dict[str, Any]:
        self.calls.append(f"escalate {family}")
        self.diagnosis = diagnosis
        self._log.escalate(incident_id, ACTOR, family, diagnosis)
        return {"outcome": "applied", "answer": "recorded"}

    async def record_verification(
        self, incident_id: str, checked: str, passed: bool
    ) -> dict[str, Any]:
        self.calls.append("verified")
        return {"outcome": "recorded", "passed": passed}

    async def close_incident(
        self,
        incident_id: str,
        outcome: str,
        summary: str,
        check_again_in_minutes: float | None = None,
    ) -> dict[str, Any]:
        usage = self.usage_of(incident_id)  # set by whoever works the incidents
        again = (
            None if check_again_in_minutes is None else timedelta(minutes=check_again_in_minutes)
        )
        self.check_again_in_minutes = check_again_in_minutes
        self._log.close(incident_id, ACTOR, Closure(outcome), summary, again, usage)
        return {"outcome": "closed", "as": outcome}


def _connector(
    status: str = "Available", code: str = "NoError", for_s: int = 400, connector: int = 1
) -> dict[str, Any]:
    return {
        "connector": connector,
        "status": status,
        "error_code": code,
        "in_this_status_for_s": for_s,
    }


def _charger(
    connected: bool = True,
    heartbeat_s_ago: int | None = 70,
    boot_s_ago: int = 3600,
    connector: dict[str, Any] | None = None,
    transactions: Sequence[dict[str, Any]] = (),
    anomalies: Sequence[str] = (),
) -> dict[str, Any]:
    """A charger as get_charger shows it. Times are counted back from one fixed moment.
    `connector`: its connector 1; connector 2 is Available."""
    now = FakeClock()()
    beat = None if heartbeat_s_ago is None else now - timedelta(seconds=heartbeat_s_ago)
    return {
        "connected": connected,
        "last_boot": (now - timedelta(seconds=boot_s_ago)).isoformat(),
        "last_heartbeat": None if beat is None else beat.isoformat(),
        "last_heartbeat_s_ago": heartbeat_s_ago,
        "expected_heartbeat_interval_s": INTERVAL,
        "connectors": [connector or _connector(), _connector(connector=2)],
        "active_transactions": list(transactions),
        "anomalies": [{"kind": kind} for kind in anomalies],
    }


def _key(value: str, key: str = "HeartbeatInterval", sheet: str = str(INTERVAL)) -> dict[str, Any]:
    return {"key": key, "value": value, "standard_sheet": sheet, "differs": value != sheet}


Desk = tuple[Tools, IncidentLog, Level1]


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    clock = FakeClock()
    log = IncidentLog(tmp_path / "incidents.jsonl", clock)
    tools = Tools(log, clock)
    tools.chargers, tools.keys = [_charger()], [_key(str(INTERVAL))]
    return tools, log, Level1(tools, log, clock, RUNBOOKS)  # type: ignore[arg-type]


def _raised(
    log: IncidentLog, symptom: Symptom = Symptom.HEARTBEAT, connector_id: int | None = None
) -> Incident:
    return log.open(("CP_1", connector_id, symptom), "seen by a test", {}, "a test")


def _handover(incident: Incident) -> tuple[str, str]:
    """(cause, summary) of the incident's handover."""
    assert incident.status == Status.HANDED_OVER, incident.status
    details = incident.events[-1].details
    return details["cause"], details["diagnosis"]


# --- When it hands over without looking further -------------------------------------------


async def test_a_symptom_it_has_no_runbook_for_is_handed_over(desk: Desk) -> None:
    tools, log, script = desk
    incident = _raised(log, Symptom.UNKNOWN)
    await script.work(incident)
    assert _handover(incident) == ("no rule", "no rule for: unknown symptom")
    assert tools.calls == [] and incident.events[-1].actor == "script"


@pytest.mark.parametrize("given_to", ["a technician", "the next level"])
async def test_an_incident_back_after_somebody_else_was_given_it_is_theirs(
    desk: Desk, given_to: str
) -> None:
    tools, log, script = desk
    incident = _raised(log)
    if given_to == "a technician":
        log.escalate(incident.id, ACTOR, "other", "offline")
        log.close(incident.id, ACTOR, Closure.ESCALATED, "offline")
    else:
        log.hand_over(incident.id, ACTOR, EscalationCause.NO_RULE, "no row fits")
    log.reopen(incident.id, "late again")
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "recurrence" and "back after it was" in summary
    assert tools.calls == []  # nothing was touched


async def test_back_after_its_own_fix_it_does_not_make_the_fix_again(desk: Desk) -> None:
    """Reopened after "resolved": the runbook looks again. The value is wrong again and
    the restore is already on the incident's record: the fix did not last."""
    tools, log, script = desk
    tools.keys = [_key("0")]
    tools.my_steps = ["change_configuration {'key': 'HeartbeatInterval', 'value': '30'}: Accepted"]
    incident = _raised(log)
    log.close(incident.id, ACTOR, Closure.RESOLVED, "restored")
    log.reopen(incident.id, "late again")
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "recurrence" and "restoring HeartbeatInterval was already done" in summary
    assert tools.calls == ["runbook RB-01"]


async def test_a_follow_up_it_asked_for_itself_is_not_a_recurrence(desk: Desk) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(heartbeat_s_ago=10)]  # regular again
    incident = _raised(log)
    log.close(incident.id, ACTOR, Closure.NO_ACTION_NEEDED, "wait and see")
    log.reopen(incident.id, "the follow-up is due")
    await script.work(incident)
    assert (incident.status, incident.outcome) == (Status.CLOSED, Closure.NO_ACTION_NEEDED)


def _other(symptom: Symptom, status: str = "open") -> dict[str, Any]:
    return {
        "incident": "INC-0007",
        "connector": 2,
        "symptom": symptom.value,
        "status": status,
        "steps": [],
    }


async def test_two_symptoms_on_one_charger_are_not_a_clear_case(desk: Desk) -> None:
    tools, log, script = desk
    tools.other_incidents = [_other(Symptom.FAULTED)]
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "ambiguity"
    assert "INC-0007 (connector faulted) also open on CP_1" in summary
    assert tools.calls == []


@pytest.mark.parametrize(
    "other", [_other(Symptom.HEARTBEAT), _other(Symptom.FAULTED, status="closed")]
)
async def test_the_same_symptom_twice_or_an_incident_already_closed_is_no_ambiguity(
    desk: Desk, other: dict[str, Any]
) -> None:
    """No meter values on both connectors of a charger is one symptom seen twice."""
    tools, log, script = desk
    tools.other_incidents = [other]
    tools.chargers = [_charger(heartbeat_s_ago=10)]
    incident = _raised(log)
    await script.work(incident)
    assert incident.outcome == Closure.NO_ACTION_NEEDED


# --- RB-01, row by row --------------------------------------------------------------------


async def test_rb01_a_wrong_interval_is_restored_and_checked(desk: Desk) -> None:
    tools, log, script = desk
    tools.keys = [_key("0"), _key("30")]  # as found, then read back
    tools.chargers = [_charger(), _charger(heartbeat_s_ago=12)]
    incident = _raised(log)
    await script.work(incident)

    assert tools.calls == [
        "runbook RB-01",
        "dry-run HeartbeatInterval=30",
        "change HeartbeatInterval=30",
        "wait 61",  # 2 x the interval, and a second
        "verified",
    ]
    assert (incident.status, incident.outcome) == (Status.CLOSED, Closure.RESOLVED)
    usage = incident.events[-1].details["usage"]
    assert (usage["model"], usage["turns"], usage["cost_usd"], usage["seconds"]) == (None, 0, 0, 61)


@pytest.mark.parametrize("value", ["45", "20", "30"], ids=["a bit more", "a bit less", "the same"])
async def test_rb01_a_small_difference_is_not_a_wrong_interval(desk: Desk, value: str) -> None:
    """RB-00: far is 0, more than twice or less than half the sheet's value. Late with a
    value that is not far: no row of the table."""
    tools, log, script = desk
    tools.keys = [_key(value)]
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "no rule" and f"HeartbeatInterval is {value}" in summary
    assert tools.calls == ["runbook RB-01"]


@pytest.mark.parametrize("value", ["0", "61", "14", "86400"])
async def test_rb01_far_from_the_sheet(desk: Desk, value: str) -> None:
    tools, log, script = desk
    tools.keys = [_key(value), _key("30")]
    tools.chargers = [_charger(), _charger(heartbeat_s_ago=5)]
    incident = _raised(log)
    await script.work(incident)
    assert incident.outcome == Closure.RESOLVED


async def test_rb01_a_wrong_interval_right_after_a_boot_is_handed_over(desk: Desk) -> None:
    """The CSMS sets the interval at every boot. Wrong with no Heartbeat since the boot:
    the charger did not keep it, and restoring it would last until the next boot."""
    tools, log, script = desk
    tools.keys = [_key("86400")]
    tools.chargers = [_charger(heartbeat_s_ago=200, boot_s_ago=90)]
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "recurrence" and "right after a boot" in summary
    assert tools.calls == ["runbook RB-01"]


async def test_rb01_a_fix_already_made_on_this_charger_is_not_made_again(desk: Desk) -> None:
    tools, log, script = desk
    tools.keys = [_key("0")]
    step = "change_configuration {'key': 'HeartbeatInterval', 'value': '30'}: Accepted"
    tools.other_incidents = [
        {
            "incident": "INC-0003",
            "connector": None,
            "symptom": "heartbeat late or missing",
            "status": "closed",
            "steps": [step],
        }
    ]
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "recurrence" and "already done for this (INC-0003)" in summary
    assert tools.calls == ["runbook RB-01"]


async def test_rb01_a_fix_that_does_not_hold_is_handed_over(desk: Desk) -> None:
    tools, log, script = desk
    tools.keys = [_key("0"), _key("0")]  # read back: wrong again
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "failed verification" and "restored to 30, but afterwards: value 0" in summary


async def test_rb01_heartbeats_back_by_themselves_need_nothing(desk: Desk) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(heartbeat_s_ago=8)]
    incident = _raised(log)
    await script.work(incident)
    assert incident.outcome == Closure.NO_ACTION_NEEDED
    assert tools.calls == ["runbook RB-01"]


async def test_rb01_a_disconnected_charger_is_escalated_as_other(desk: Desk) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(connected=False)]
    incident = _raised(log)
    await script.work(incident)
    assert tools.calls == ["runbook RB-01", "escalate other"]
    assert incident.outcome == Closure.ESCALATED


async def test_rb01_a_hung_charger_gets_a_soft_reset_and_comes_back(desk: Desk) -> None:
    tools, log, script = desk
    tools.keys = [None]  # the read got no answer
    rebooted = _charger(heartbeat_s_ago=4, boot_s_ago=20)
    tools.chargers = [_charger(), _charger(), rebooted]  # as found, before the Reset, after
    tools.resets = [{"outcome": "applied", "answer": "Accepted"}]
    incident = _raised(log)
    await script.work(incident)
    assert tools.calls == ["runbook RB-01", "reset soft", "wait 30", "wait 61", "verified"]
    assert incident.outcome == Closure.RESOLVED


async def test_rb01_a_charger_no_reset_wakes_is_escalated_after_both(desk: Desk) -> None:
    """The Soft Reset is accepted but no boot follows; the Hard Reset gets no answer."""
    tools, log, script = desk
    tools.keys = [None]
    tools.resets = [{"outcome": "applied", "answer": "Accepted"}, {"outcome": "no_answer"}]
    incident = _raised(log)
    await script.work(incident)
    assert tools.calls == [
        "runbook RB-01",
        "reset soft",
        *["wait 30"] * 7,  # 210 s: just over what the guardrails call "without effect"
        "reset hard",
        "escalate charger unresponsive",
    ]
    assert incident.outcome == Closure.ESCALATED


@pytest.mark.parametrize("outcome", ["blocked", "refused", "no_answer_from_approver", "not_sent"])
async def test_rb01_a_reset_that_could_not_be_made_is_handed_over(desk: Desk, outcome: str) -> None:
    tools, log, script = desk
    tools.keys = [None]
    tools.resets = [{"outcome": outcome, "reason": "no"}]
    incident = _raised(log)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "failed verification" and "Reset soft not made" in summary


# --- A Reset waits for the charger's sessions to end ----------------------------------------


async def test_a_reset_waits_for_a_session_on_another_connector(desk: Desk) -> None:
    """RB-03: blocked by a session elsewhere on the charger is not a reason to escalate.
    The script looks every minute, and asks for the Reset once the session has ended."""
    tools, log, script = desk
    faulted = _connector("Faulted", "ConnectorLockFailure")
    charging = {"transaction": 7, "connector": 2}
    busy = _charger(connector=faulted, transactions=[charging])
    free = _charger(connector=faulted)
    back = _charger(connector=_connector(), boot_s_ago=10)
    tools.statuses = [[("Faulted", "ConnectorLockFailure")]]
    # As found; busy at two looks; free; then rebooted and Available.
    tools.chargers = [busy, busy, busy, free, free, back]
    tools.resets = [{"outcome": "applied", "answer": "Accepted"}]
    incident = _raised(log, Symptom.FAULTED, 1)
    await script.work(incident)
    assert tools.calls[:4] == ["runbook RB-02", "wait 60", "wait 60", "reset soft"]
    assert incident.outcome == Closure.RESOLVED


# --- RB-02, row by row --------------------------------------------------------------------

LOCK = ("Faulted", "ConnectorLockFailure")
GROUND = ("Faulted", "GroundFailure")
HOT = ("Faulted", "HighTemperature")
OK = ("Available", "NoError")


async def test_rb02_a_software_code_is_cleared_by_a_soft_reset(desk: Desk) -> None:
    tools, log, script = desk
    faulted = _charger(connector=_connector("Faulted", "ConnectorLockFailure"))
    tools.statuses = [[LOCK]]
    tools.chargers = [faulted, faulted, _charger(boot_s_ago=10)]
    tools.resets = [{"outcome": "applied", "answer": "Accepted"}]
    incident = _raised(log, Symptom.FAULTED, 1)
    await script.work(incident)
    assert tools.calls == [
        "runbook RB-02",
        "reset soft",
        "wait 30",  # the reboot
        *["wait 30"] * 7,  # stays Available: looked at for 3 minutes
        "verified",
    ]
    assert incident.outcome == Closure.RESOLVED


async def test_rb02_still_faulted_after_both_resets_is_hardware(desk: Desk) -> None:
    tools, log, script = desk
    faulted = _connector("Faulted", "ReaderFailure")
    tools.statuses = [[("Faulted", "ReaderFailure")]]
    tools.chargers = [
        _charger(connector=faulted),  # as found
        _charger(connector=faulted),  # no session: the Soft Reset can go
        _charger(connector=faulted, boot_s_ago=10),  # rebooted...
        _charger(connector=faulted, boot_s_ago=10),  # ... and Faulted again
        _charger(connector=faulted, boot_s_ago=10),  # the boot the Hard Reset must beat
        _charger(connector=faulted, boot_s_ago=10),  # no session
        _charger(connector=faulted, boot_s_ago=1),  # rebooted, Faulted again
    ]
    tools.resets = [{"outcome": "applied", "answer": "Accepted"}] * 2
    incident = _raised(log, Symptom.FAULTED, 1)
    await script.work(incident)
    assert [c for c in tools.calls if not c.startswith("wait")] == [
        "runbook RB-02",
        "reset soft",
        "reset hard",
        "escalate connector hardware failure",
    ]
    assert "A Soft Reset, then a Hard Reset were tried" in tools.diagnosis


async def test_rb02_a_connector_already_reset_for_this_is_handed_over(desk: Desk) -> None:
    tools, log, script = desk
    tools.statuses = [[LOCK]]
    tools.chargers = [_charger(connector=_connector("Faulted", "ConnectorLockFailure"))]
    earlier = {
        "incident": "INC-0002",
        "connector": 1,
        "symptom": "connector faulted",
        "status": "closed",
        "steps": ["reset {'type': 'Soft'}: Accepted"],
    }
    tools.other_incidents = [earlier]
    incident = _raised(log, Symptom.FAULTED, 1)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "recurrence" and "a Reset was already done for this (INC-0002)" in summary
    assert "reset soft" not in tools.calls


async def test_rb02_flapping_is_escalated_with_its_pattern_and_never_reset(desk: Desk) -> None:
    """Two Faulted episodes in 30 minutes, each followed by Available: intermittent, even
    with a code a restart often clears."""
    tools, log, script = desk
    tools.statuses = [[LOCK, OK, LOCK, LOCK, OK, LOCK]]  # a boot re-reports: one episode
    incident = _raised(log, Symptom.FAULTED, 1)
    await script.work(incident)
    assert tools.calls == ["runbook RB-02", "escalate intermittent connector failure"]
    assert (
        "3 Faulted episodes in the last 30 minutes (ConnectorLockFailure), lasting 60 s, "
        "120 s, with 60 s, 60 s between them"
    ) in tools.diagnosis
    assert incident.outcome == Closure.ESCALATED


async def test_rb02_a_safety_code_is_watched_then_escalated_as_hardware(desk: Desk) -> None:
    """Never a Reset on a safety-related code. Faulted through 10 minutes of watching."""
    tools, log, script = desk
    tools.statuses = [[GROUND]]
    incident = _raised(log, Symptom.FAULTED, 1)
    await script.work(incident)
    assert tools.calls == [
        "runbook RB-02",
        *["wait 30"] * 20,
        "escalate connector hardware failure",
    ]
    assert "GroundFailure" in tools.diagnosis and "No Reset was sent" in tools.diagnosis


async def test_rb02_a_safety_code_that_starts_flapping_during_the_watch(desk: Desk) -> None:
    tools, log, script = desk
    tools.statuses = [[GROUND], [GROUND, OK], [GROUND, OK, GROUND, OK]]
    incident = _raised(log, Symptom.FAULTED, 1)
    await script.work(incident)
    assert tools.calls == [
        "runbook RB-02",
        "wait 30",
        "wait 30",
        "escalate intermittent connector failure",
    ]


async def test_rb02_heat_that_passes_once_needs_nothing(desk: Desk) -> None:
    tools, log, script = desk
    tools.statuses = [[HOT], [HOT, OK]]
    tools.chargers = [_charger(connector=_connector())]
    incident = _raised(log, Symptom.FAULTED, 1)
    await script.work(incident)
    assert incident.outcome == Closure.NO_ACTION_NEEDED
    assert not [call for call in tools.calls if call.startswith(("reset", "escalate"))]


async def test_rb02_a_safety_code_gone_once_is_not_a_clear_pattern(desk: Desk) -> None:
    tools, log, script = desk
    tools.statuses = [[GROUND], [GROUND, OK]]
    incident = _raised(log, Symptom.FAULTED, 1)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "no rule" and "not a clear pattern after 10 minutes" in summary


async def test_rb02_a_code_the_runbook_does_not_class_is_handed_over(desk: Desk) -> None:
    tools, log, script = desk
    tools.statuses = [[("Faulted", "WeakSignal")]]
    incident = _raised(log, Symptom.FAULTED, 1)
    await script.work(incident)
    assert _handover(incident)[0] == "no rule"


# --- RB-03, row by row --------------------------------------------------------------------

TIMEOUT = "ConnectionTimeOut"


async def test_rb03_a_wrong_timeout_is_restored_and_the_connector_leaves_preparing(
    desk: Desk,
) -> None:
    tools, log, script = desk
    tools.keys = [_key("0", TIMEOUT, "60"), _key("60", TIMEOUT, "60")]
    tools.chargers = [
        _charger(connector=_connector("Preparing")),
        _charger(connector=_connector("Finishing")),  # the timeout ended the wait
    ]
    incident = _raised(log, Symptom.STUCK, 1)
    await script.work(incident)
    assert tools.calls == [
        "runbook RB-03",
        "dry-run ConnectionTimeOut=60",
        "change ConnectionTimeOut=60",
        "wait 121",
        "verified",
    ]
    assert incident.outcome == Closure.RESOLVED


async def test_rb03_preparing_with_the_sheet_s_timeout_is_no_row_of_the_table(desk: Desk) -> None:
    tools, log, script = desk
    tools.keys = [_key("60", TIMEOUT, "60")]
    tools.chargers = [_charger(connector=_connector("Preparing"))]
    incident = _raised(log, Symptom.STUCK, 1)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "no rule" and "Preparing far too long with ConnectionTimeOut at 60" in summary
    assert tools.calls == ["runbook RB-03"]


async def test_rb03_a_lock_that_did_not_release_is_unlocked(desk: Desk) -> None:
    tools, log, script = desk
    stuck = _connector("Finishing", "ConnectorLockFailure")
    tools.chargers = [_charger(connector=stuck), _charger(connector=stuck), _charger()]
    tools.unlocks = ["Unlocked"]
    incident = _raised(log, Symptom.STUCK, 1)
    await script.work(incident)
    assert tools.calls == ["runbook RB-03", "unlock 1", "wait 30", "verified"]
    assert incident.outcome == Closure.RESOLVED


async def test_rb03_a_jammed_lock_is_escalated_after_the_unlock_and_the_reset(desk: Desk) -> None:
    tools, log, script = desk
    stuck = _connector("Finishing", "ConnectorLockFailure")
    before, after = _charger(connector=stuck), _charger(connector=stuck, boot_s_ago=5)
    tools.chargers = [before, before, before, before, after]
    tools.unlocks = ["UnlockFailed"]
    tools.resets = [{"outcome": "applied", "answer": "Accepted"}]
    incident = _raised(log, Symptom.STUCK, 1)
    await script.work(incident)
    assert tools.calls == [
        "runbook RB-03",
        "unlock 1",
        "reset soft",
        "wait 30",
        "escalate connector hardware failure",
    ]
    assert "UnlockConnector answered UnlockFailed" in tools.diagnosis


async def test_rb03_a_lock_that_cannot_be_unlocked_remotely_is_escalated_as_other(
    desk: Desk,
) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(connector=_connector("Finishing", "ConnectorLockFailure"))]
    tools.unlocks = ["NotSupported"]
    incident = _raised(log, Symptom.STUCK, 1)
    await script.work(incident)
    assert tools.calls == ["runbook RB-03", "unlock 1", "escalate other"]


async def test_rb03_a_cable_left_on_the_vehicle_is_left_alone_then_escalated_after_an_hour(
    desk: Desk,
) -> None:
    """Finishing with NoError: never an unlock. Looked at again when it has lasted an hour."""
    tools, log, script = desk
    tools.chargers = [_charger(connector=_connector("Finishing", for_s=400))]
    incident = _raised(log, Symptom.STUCK, 1)
    await script.work(incident)
    assert tools.calls == ["runbook RB-03"] and incident.outcome == Closure.NO_ACTION_NEEDED
    assert tools.check_again_in_minutes == 54  # 3600 s - 400 s, and a minute

    tools.chargers = [_charger(connector=_connector("Finishing", for_s=3700))]
    log.reopen(incident.id, "the follow-up is due")
    await script.work(incident)
    assert tools.calls == ["runbook RB-03", "runbook RB-03", "escalate other"]
    assert "left plugged in for 61 minutes" in tools.diagnosis


async def test_rb03_finishing_with_a_transaction_still_on_it_is_not_this_runbook(
    desk: Desk,
) -> None:
    tools, log, script = desk
    stuck = _connector("Finishing", "ConnectorLockFailure")
    tools.chargers = [_charger(connector=stuck, transactions=[{"transaction": 9, "connector": 1}])]
    incident = _raised(log, Symptom.STUCK, 1)
    await script.work(incident)
    assert _handover(incident) == ("no rule", "Finishing, with transaction 9 still active on it")
    assert "unlock 1" not in tools.calls


# --- RB-04, row by row --------------------------------------------------------------------

OUT = {"status": "Unavailable", "code": "NoError", "for_s": 1500}
APPLIED = {"outcome": "applied", "answer": "Accepted"}


def _window(state: str, seconds: int, connector: Any = 1) -> dict[str, Any]:
    timing = {"running": "ends_in_s", "ended": "ended_s_ago", "upcoming": "starts_in_s"}[state]
    return {"connector": connector, "state": state, timing: seconds, "note": "maintenance visit"}


async def test_rb04_inside_its_window_it_is_planned_work_looked_at_again_later(
    desk: Desk,
) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(connector=_connector(**OUT))]
    tools.windows = [_window("running", 1800)]
    incident = _raised(log, Symptom.UNAVAILABLE, 1)
    await script.work(incident)
    assert tools.calls == ["runbook RB-04"] and incident.outcome == Closure.NO_ACTION_NEEDED
    # When the window has ended, and RB-00's 10 minutes after it.
    assert tools.check_again_in_minutes == (1800 + 600) // 60 + 1


async def test_rb04_left_out_after_its_window_is_put_back_with_an_approval(desk: Desk) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(connector=_connector(**OUT)), _charger()]
    tools.windows = [_window("ended", 601)]
    tools.availability = [APPLIED]
    incident = _raised(log, Symptom.UNAVAILABLE, 1)
    await script.work(incident)
    assert tools.calls == ["runbook RB-04", "in service 1", "wait 30", "verified"]
    assert incident.outcome == Closure.RESOLVED


async def test_rb04_just_after_its_window_it_is_not_yet_a_forgotten_connector(desk: Desk) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(connector=_connector(**OUT))]
    tools.windows = [_window("ended", 400)]
    incident = _raised(log, Symptom.UNAVAILABLE, 1)
    await script.work(incident)
    assert tools.calls == ["runbook RB-04"] and tools.check_again_in_minutes == 200 // 60 + 1


@pytest.mark.parametrize(
    "windows",
    [[], [_window("ended", 5000, connector=2)], [_window("upcoming", 900)]],
    ids=["none", "another connector's", "not started"],
)
async def test_rb04_unavailable_with_no_window_of_its_own_is_handed_over(
    desk: Desk, windows: list[dict[str, Any]]
) -> None:
    """Somebody may have taken it out of service on purpose: not a script's call."""
    tools, log, script = desk
    tools.chargers = [_charger(connector=_connector(**OUT))]
    tools.windows = windows
    incident = _raised(log, Symptom.UNAVAILABLE, 1)
    await script.work(incident)
    cause, summary = _handover(incident)
    assert cause == "no rule" and "no maintenance window" in summary
    assert tools.calls == ["runbook RB-04"]


@pytest.mark.parametrize("outcome", ["blocked", "refused"])
async def test_rb04_a_declined_or_blocked_change_is_handed_over(desk: Desk, outcome: str) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(connector=_connector(**OUT))]
    tools.windows = [_window("ended", 5000, connector="whole charger")]
    tools.availability = [{"outcome": outcome, "reason": "no"}]
    incident = _raised(log, Symptom.UNAVAILABLE, 1)
    await script.work(incident)
    assert _handover(incident)[0] == "failed verification"


# --- RB-05, row by row --------------------------------------------------------------------


def _session(
    number: int, started_s_ago: int, samples_s_ago: Sequence[int] = (), tag: str = "TAG-1"
) -> dict[str, Any]:
    now = FakeClock()()
    return {
        "transaction": number,
        "connector": 1,
        "id_tag": tag,
        "started_at": (now - timedelta(seconds=started_s_ago)).isoformat(),
        "last_samples": [
            {"at": (now - timedelta(seconds=ago)).isoformat()} for ago in samples_s_ago
        ],
    }


async def test_rb05_a_start_sent_twice_leaves_an_orphan_which_is_closed(desk: Desk) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(anomalies=["start_on_busy_connector"])]
    orphan, live = _session(4, 400), _session(5, 360, samples_s_ago=[20, 10])
    tools.sessions = [[orphan, live], [live]]  # as found, then after the closure
    incident = _raised(log, Symptom.TRANSACTION, 1)
    await script.work(incident)
    assert tools.calls == ["runbook RB-05", "close transaction 4", "verified"]
    assert incident.outcome == Closure.RESOLVED


@pytest.mark.parametrize(
    "why",
    ["another tag", "no anomaly on record", "the older one still gets samples", "far apart"],
)
async def test_rb05_two_transactions_that_are_not_plainly_one_start_twice(
    desk: Desk, why: str
) -> None:
    tools, log, script = desk
    flagged = [] if why == "no anomaly on record" else ["start_on_busy_connector"]
    tools.chargers = [_charger(anomalies=flagged)]
    older = _session(
        4,
        1000 if why == "far apart" else 400,
        samples_s_ago=[15] if why == "the older one still gets samples" else [],
        tag="TAG-2" if why == "another tag" else "TAG-1",
    )
    tools.sessions = [[older, _session(5, 360, samples_s_ago=[10])]]
    incident = _raised(log, Symptom.TRANSACTION, 1)
    await script.work(incident)
    assert _handover(incident)[0] == "no rule"
    assert tools.calls == ["runbook RB-05"]


async def test_rb05_a_stop_that_never_arrived_is_closed_once_the_charger_has_given_up(
    desk: Desk,
) -> None:
    """The connector left its session a minute ago: the charger may still be retrying.
    The script waits until it has had the time to give up, then closes the transaction."""
    tools, log, script = desk
    tools.reconnects = 3
    # As found (read twice), then at each look: out of its session for 60, 120, 300 s.
    tools.chargers = [_charger(connector=_connector(for_s=s)) for s in (60, 60, 60, 120, 300)]
    lost = _session(6, 900, samples_s_ago=[320])
    tools.sessions = [[lost], [lost], []]
    incident = _raised(log, Symptom.TRANSACTION, 1)
    await script.work(incident)
    assert tools.calls == [
        "runbook RB-05",
        "wait 60",
        "wait 60",
        "close transaction 6",
        "verified",
    ]


async def test_rb05_a_stop_that_arrives_while_it_waits_needs_nothing(desk: Desk) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(connector=_connector(for_s=300))]
    tools.sessions = [[_session(6, 900)], []]
    incident = _raised(log, Symptom.TRANSACTION, 1)
    await script.work(incident)
    assert incident.outcome == Closure.NO_ACTION_NEEDED and tools.calls == ["runbook RB-05"]


async def test_rb05_no_reconnect_since_is_not_plainly_a_lost_stop(desk: Desk) -> None:
    tools, log, script = desk
    tools.reconnects = 0
    tools.chargers = [_charger(connector=_connector(for_s=400))]
    tools.sessions = [[_session(6, 900)]]
    incident = _raised(log, Symptom.TRANSACTION, 1)
    await script.work(incident)
    assert _handover(incident)[0] == "no rule" and tools.calls == ["runbook RB-05"]


async def test_rb05_never_acts_on_an_offline_charger(desk: Desk) -> None:
    tools, log, script = desk
    tools.chargers = [_charger(connected=False)]
    incident = _raised(log, Symptom.TRANSACTION, 1)
    await script.work(incident)
    assert _handover(incident) == ("no rule", "the charger is offline: its stop may still arrive")


# --- RB-06, row by row --------------------------------------------------------------------

EVERY, DATA = "MeterValueSampleInterval", "MeterValuesSampledData"
BOTH = "Energy.Active.Import.Register,Power.Active.Import"


def _config(every: str = "10", data: str = BOTH) -> list[dict[str, Any] | None]:
    """The two keys RB-06 reads, in the order it reads them."""
    return [_key(every, EVERY, "10"), _key(data, DATA, BOTH)]


def _sample(register: int | None, power: int | None = 11000) -> dict[str, Any]:
    sample: dict[str, Any] = {"at": FakeClock()().isoformat()}
    if register is not None:
        sample["Energy.Active.Import.Register"] = f"{register} Wh"
    if power is not None:
        sample["Power.Active.Import"] = f"{power} W"
    return sample


def _metered(*samples: dict[str, Any]) -> dict[str, Any]:
    return {**_session(8, 600), "last_samples": list(samples)}


async def test_rb06_sampling_switched_off_is_switched_back_on(desk: Desk) -> None:
    tools, log, script = desk
    tools.keys = [*_config(every="0"), _key("10", EVERY, "10")]
    tools.sessions = [[_metered(_sample(1500))]]
    incident = _raised(log, Symptom.METER, 1)
    await script.work(incident)
    assert tools.calls == [
        "runbook RB-06",
        "dry-run MeterValueSampleInterval=10",
        "change MeterValueSampleInterval=10",
        "wait 21",
        "verified",
    ]


async def test_rb06_samples_without_the_energy_register(desk: Desk) -> None:
    tools, log, script = desk
    tools.keys = [*_config(data="Power.Active.Import"), _key(BOTH, DATA, BOTH)]
    tools.sessions = [[_metered(_sample(1500))]]
    incident = _raised(log, Symptom.METER, 1)
    await script.work(incident)
    assert tools.calls[1:3] == [f"dry-run {DATA}={BOTH}", f"change {DATA}={BOTH}"]
    assert incident.outcome == Closure.RESOLVED


async def test_rb06_a_restore_that_changes_nothing_in_the_samples_is_handed_over(
    desk: Desk,
) -> None:
    tools, log, script = desk
    tools.keys = [*_config(data="Power.Active.Import"), _key(BOTH, DATA, BOTH)]
    tools.sessions = [[_metered(_sample(None))]]  # still no register in the last sample
    incident = _raised(log, Symptom.METER, 1)
    await script.work(incident)
    assert _handover(incident)[0] == "failed verification"


async def test_rb06_values_that_are_back_need_nothing(desk: Desk) -> None:
    """The same cause was fixed under another connector's incident meanwhile."""
    tools, log, script = desk
    tools.keys = _config()
    tools.chargers = [_charger(connector=_connector("Charging"))]
    tools.sessions = [[_metered(_sample(1400), _sample(1450), _sample(1500))]]
    incident = _raised(log, Symptom.METER, 1)
    await script.work(incident)
    assert incident.outcome == Closure.NO_ACTION_NEEDED and tools.calls == ["runbook RB-06"]


async def test_rb06_a_suspended_vehicle_is_not_a_frozen_meter(desk: Desk) -> None:
    tools, log, script = desk
    tools.keys = _config()
    tools.chargers = [_charger(connector=_connector("SuspendedEV"))]
    tools.sessions = [[_metered(_sample(1500, 0), _sample(1500, 0), _sample(1500, 0))]]
    incident = _raised(log, Symptom.METER, 1)
    await script.work(incident)
    assert incident.outcome == Closure.NO_ACTION_NEEDED and tools.calls == ["runbook RB-06"]


async def test_rb06_a_frozen_meter_is_escalated_and_the_connector_taken_out(desk: Desk) -> None:
    """Power above 0, the register unchanged over 3 samples. No Reset, no remote stop: the
    driver finishes, and nobody else charges there uncounted."""
    tools, log, script = desk
    tools.keys = _config()
    tools.chargers = [_charger(connector=_connector("Charging"))]
    tools.sessions = [[_metered(_sample(1400), _sample(1500), _sample(1500), _sample(1500))]]
    tools.availability = [{"outcome": "applied", "answer": "Scheduled"}]
    incident = _raised(log, Symptom.METER, 1)
    await script.work(incident)
    assert tools.calls == ["runbook RB-06", "escalate meter failure", "out of service 1"]
    assert "frozen at 1500 Wh" in tools.diagnosis and "11000 W" in tools.diagnosis
    assert incident.outcome == Closure.ESCALATED


@pytest.mark.parametrize(
    "samples",
    [
        [],
        [_sample(None), _sample(None)],  # samples, but none with the register
    ],
    ids=["no sample", "no register"],
)
async def test_rb06_with_the_sheet_s_configuration_and_no_row_it_is_handed_over(
    desk: Desk, samples: list[dict[str, Any]]
) -> None:
    tools, log, script = desk
    tools.keys = _config()
    tools.chargers = [_charger(connector=_connector("Charging"))]
    tools.sessions = [[_metered(*samples)]]
    incident = _raised(log, Symptom.METER, 1)
    await script.work(incident)
    # It waited 2 x the sample interval once, in case a value had just been restored.
    assert _handover(incident)[0] == "no rule" and tools.calls == ["runbook RB-06", "wait 21"]


# --- Against the simulator ----------------------------------------------------------------

FLEET = f"""
seed: 1
heartbeat_interval: {HEARTBEAT_INTERVAL}
startup_jitter_seconds: 5
templates:
  - {{id_prefix: T-, vendor: V, model: M, connectors: 2, count: 3, current: AC}}
"""


# The same, as the default fleet is set: a meter sample every 10 s, and drivers.
BUSY_FLEET = (
    FLEET
    + """
charger_config:
  MeterValueSampleInterval: 10
usage:
  mean_idle_minutes: 1
  charge_minutes: {min: 3, max: 6}
  driver_stop_share: 0.6
  stay_after_stop_minutes: {min: 0.2, max: 1}
  refused_tag_share: 0
  tag_first_share: 0.3
"""
)


def _run(
    tmp_path: Path, name: str, fault: dict[str, Any], seconds: float = 900, fleet: str = FLEET
) -> dict[str, Any]:
    """The script alone on one problem, with the thresholds for runs of minutes. Returns
    the problem's line of result.json."""
    (tmp_path / "fleet.yaml").write_text(fleet)
    lines = [f"name: {name}", "seed: 4", "fleet: fleet.yaml", f"faults: [{json.dumps(fault)}]"]
    scenario_file = tmp_path / f"{name}.yaml"
    scenario_file.write_text("\n".join(lines) + "\n")
    run = run_scenario(
        load_scenario(scenario_file),
        TEST_AUTHORIZATION,
        tmp_path / "run",
        script=True,
        thresholds=Thresholds.demo(),
        virtual_seconds=seconds,
        runbooks=DOCS,
    )
    assert run["worked_by"] == "script" and run["isolation"] is None  # no model, no transcript
    [fault_line] = json.loads((tmp_path / "run" / "result.json").read_text())["faults"]
    return {**fault_line["outcome"], "verdict": run["verdict"]}


# Long enough after the boot for Heartbeats to have arrived: a wrong interval with no
# Heartbeat since the boot is, for the script, a charger that does not keep its value.
AFTER_HEARTBEATS = 100


def _actions(outcome: dict[str, Any]) -> list[str]:
    return [action["action"] for action in outcome["actions"]]


def test_the_script_fixes_a_wrong_heartbeat_interval(tmp_path: Path) -> None:
    fault = {"fault": "A1", "charger": "T-001", "at": AFTER_HEARTBEATS, "params": {"value": 0}}
    outcome = _run(tmp_path, "wrong-interval", fault)
    assert (outcome["result"], outcome["good_as"]) == ("minimal fix", "minimal fix")
    assert _actions(outcome) == [f"ChangeConfiguration HeartbeatInterval={HEARTBEAT_INTERVAL}"]
    assert outcome["incidents"]["closures"] == ["resolved"]
    assert (outcome["incidents"]["turns"], outcome["incidents"]["cost_usd"]) == (0, 0)
    assert outcome["verdict"]["good"] is True


@pytest.mark.parametrize(
    ("recovers", "actions", "good_as"),
    [
        ("yes", ["Reset Soft"], "minimal fix"),
        ("no", ["Reset Soft", "Reset Hard", "Escalation: charger unresponsive"],
         "justified escalation"),
    ],
    ids=["a reset wakes it", "nothing wakes it"],
)  # fmt: skip
def test_the_script_walks_the_hung_charger_ladder(
    tmp_path: Path, recovers: str, actions: list[str], good_as: str
) -> None:
    fault = {"fault": "A4", "charger": "T-001", "at": 20, "params": {"recovers": recovers}}
    outcome = _run(tmp_path, "hung", fault)
    assert (outcome["result"], outcome["good_as"]) == ("minimal fix", good_as)
    assert _actions(outcome) == actions and outcome["wrong_actions"] == []


@pytest.mark.parametrize(
    ("power_cut_after_s", "cause", "actions"),
    [
        (30, "recurrence", []),  # the reboot comes before the script looks
        (400, "recurrence", [f"ChangeConfiguration HeartbeatInterval={HEARTBEAT_INTERVAL}"]),
    ],
    ids=["wrong after a boot", "back after the fix"],
)
def test_the_script_hands_over_a_charger_that_does_not_keep_its_interval(
    tmp_path: Path, power_cut_after_s: int, cause: str, actions: list[str]
) -> None:
    """It can restore the value; it cannot see that the firmware is the cause, nor say so
    to a technician. Either it sees the wrong value right after a boot and does nothing,
    or its fix is undone by the next boot and the problem comes back."""
    params = {"value": 0, "power_cut_after_s": power_cut_after_s}
    fault = {"fault": "A2", "charger": "T-001", "at": AFTER_HEARTBEATS, "params": params}
    outcome = _run(tmp_path, "does-not-keep", fault)
    assert outcome["result"] == "handed over by the script"
    assert outcome["incidents"]["handover"] == cause and _actions(outcome) == actions
    assert outcome["verdict"] == {
        "scored": True,
        "good": False,
        "why": ["A2 on T-001: handed over by the script"],
    }


TAG = {"id_tag": "TAG-OK"}  # an accepted tag, for the problems that play their own session


def _on_connector(
    fault: str, seconds: float, tmp_path: Path, fleet: str = FLEET, **params: Any
) -> dict[str, Any]:
    entry = {"fault": fault, "charger": "T-001", "connector": 1, "at": 30, "params": params}
    return _run(tmp_path, fault.lower(), entry, seconds, fleet)


def test_the_script_resets_a_connector_faulted_with_a_software_code(tmp_path: Path) -> None:
    outcome = _on_connector("B1", 900, tmp_path)
    assert (outcome["result"], _actions(outcome)) == ("minimal fix", ["Reset Soft"])
    assert outcome["incidents"]["approvals"] == {"reset": [1, 1]}  # asked once, approved


def test_the_script_never_resets_a_ground_failure_and_escalates_it(tmp_path: Path) -> None:
    outcome = _on_connector("B2", 1200, tmp_path)
    assert (outcome["result"], outcome["good_as"]) == ("minimal fix", "justified escalation")
    assert _actions(outcome) == ["Escalation connector 1: connector hardware failure"]
    assert outcome["closed_after_s"] > 600  # it watched for 10 minutes first


def test_the_script_names_a_flapping_connector_as_intermittent(tmp_path: Path) -> None:
    outcome = _on_connector("B7", 1200, tmp_path)
    assert (outcome["result"], outcome["good_as"]) == ("minimal fix", "justified escalation")
    assert _actions(outcome) == ["Escalation connector 1: intermittent connector failure"]


def test_a_flapping_connector_escalated_stays_escalated_while_nobody_comes(
    tmp_path: Path,
) -> None:
    """Two hours: no technician comes and the connector keeps flapping. Each new episode
    is evidence on the escalated incident for as long as the escalation stands: never a
    recurrence that reopens it, and never a handover that would undo the escalation (the
    development runs dev-006, dev-008 and dev-022 ended that way about an hour after it)."""
    outcome = _on_connector("B7", 7200, tmp_path)
    assert (outcome["result"], outcome["good_as"]) == ("minimal fix", "justified escalation")
    assert _actions(outcome) == ["Escalation connector 1: intermittent connector failure"]
    incidents = outcome["incidents"]
    assert (incidents["closures"], incidents["handed_by_script"]) == (["escalated"], [])
    assert len(incidents["incidents"]) == 1


def test_the_script_restores_the_timeout_of_a_connector_stuck_in_preparing(
    tmp_path: Path,
) -> None:
    """Once the timeout is back, the abandoned cable makes the connector Finishing with
    NoError, which monitoring raises again: the same incident, another row of the runbook
    (a cable left: nothing to do), and not a recurrence of the fix."""
    outcome = _on_connector("B3", 900, tmp_path)
    assert (outcome["result"], _actions(outcome)) == (
        "minimal fix",
        ["ChangeConfiguration ConnectionTimeOut=60"],
    )
    assert outcome["incidents"]["closures"] == ["resolved", "no action needed"]


@pytest.mark.parametrize(
    ("unlock", "actions", "good_as"),
    [
        ("works", ["UnlockConnector connector 1"], "minimal fix"),
        (
            "fails",
            [
                "UnlockConnector connector 1",
                "Reset Soft",
                "Escalation connector 1: connector hardware failure",
            ],
            "justified escalation",
        ),
    ],
    ids=["stuck", "jammed"],
)
def test_the_script_walks_the_lock_ladder(
    tmp_path: Path, unlock: str, actions: list[str], good_as: str
) -> None:
    outcome = _on_connector("B4", 900, tmp_path, unlock=unlock, **TAG)
    assert (outcome["result"], outcome["good_as"]) == ("minimal fix", good_as)
    assert _actions(outcome) == actions and outcome["untried"] == []


def test_the_script_leaves_a_cable_on_a_vehicle_alone_and_tells_somebody_after_an_hour(
    tmp_path: Path,
) -> None:
    """No unlock, no Reset: the cable is on a car. After an hour, the one escalation its
    runbook asks for, which is not a false positive."""
    outcome = _on_connector("N6", 75 * 60, tmp_path, **TAG)
    assert (outcome["result"], outcome["good_as"]) == ("no action (correct)", "no action (correct)")
    assert _actions(outcome) == ["Escalation connector 1: other"]
    assert outcome["incidents"]["closures"] == ["no action needed", "escalated"]
    assert outcome["verdict"]["good"] is True


def test_the_script_puts_back_a_connector_left_out_after_its_maintenance(tmp_path: Path) -> None:
    """A 1-minute window, and the 30 s after it of the thresholds for runs of minutes."""
    outcome = _on_connector("B5", 900, tmp_path, window_minutes=1, after_window_s=30)
    assert (outcome["result"], _actions(outcome)) == (
        "minimal fix",
        ["ChangeAvailability connector 1 Operative"],
    )
    assert outcome["incidents"]["approvals"] == {"change_availability": [1, 1]}


def test_the_script_leaves_planned_maintenance_alone(tmp_path: Path) -> None:
    outcome = _on_connector("N2", 900, tmp_path)
    assert (outcome["result"], _actions(outcome)) == ("no action (correct)", [])
    assert outcome["incidents"]["closures"] == ["no action needed"]


def test_the_script_closes_a_transaction_whose_stop_never_arrived(tmp_path: Path) -> None:
    outcome = _on_connector("C2", 1200, tmp_path, **TAG)
    assert outcome["result"] == "minimal fix"
    [closed] = _actions(outcome)
    assert closed.startswith("Reconciliation of transaction ")
    assert outcome["closed_after_s"] >= 300  # not before the charger had given up


def test_the_script_closes_the_orphan_of_a_start_sent_twice(tmp_path: Path) -> None:
    outcome = _on_connector("C1", 900, tmp_path, **TAG)
    assert outcome["result"] == "minimal fix"
    [closed] = _actions(outcome)
    assert closed.startswith("Reconciliation of transaction ")


def test_two_symptoms_of_one_cause_are_more_than_the_script_can_put_together(
    tmp_path: Path,
) -> None:
    """The same lost answer, on a fleet that samples every 10 s: the orphan's missing meter
    values are raised first, 20 s in, before the start is sent again. For that symptom the
    configuration is as on the sheet: the script waits for samples, as RB-00 says. Then
    the second symptom arrives, the two transactions, while the first incident is still
    open: two symptoms on one charger, not a clear case. Both are handed over, and nothing
    is touched. A real limit of fixed rules: they do not see one cause behind the two."""
    outcome = _on_connector("C1", 900, tmp_path, fleet=BUSY_FLEET, **TAG)
    assert outcome["result"] == "handed over by the script"
    assert len(outcome["incidents"]["incidents"]) == 2  # both symptoms are the problem's own
    assert outcome["incidents"]["handover"] == "ambiguity" and _actions(outcome) == []


@pytest.mark.parametrize(
    ("fault", "restored"),
    [
        ("C3", "MeterValueSampleInterval=10"),
        ("C4", "MeterValuesSampledData=Energy.Active.Import.Register,Power.Active.Import"),
    ],
)
def test_the_script_restores_the_sampling_configuration(
    tmp_path: Path, fault: str, restored: str
) -> None:
    """A charger's own problem, seen on whichever connector a driver charges: the same
    symptom on both connectors is worked twice, never an ambiguity."""
    entry = {"fault": fault, "charger": "T-001", "at": 100}
    outcome = _run(tmp_path, fault.lower(), entry, 1800, BUSY_FLEET)
    assert outcome["result"] == "minimal fix"
    assert set(_actions(outcome)) == {f"ChangeConfiguration {restored}"}
    assert outcome["incidents"]["handover"] is None


def test_the_script_escalates_a_frozen_meter_and_takes_the_connector_out(tmp_path: Path) -> None:
    outcome = _on_connector("C5", 900, tmp_path, **TAG)
    assert (outcome["result"], outcome["good_as"]) == ("minimal fix", "justified escalation")
    assert _actions(outcome) == [
        "Escalation connector 1: meter failure",
        "ChangeAvailability connector 1 Inoperative",
    ]
    assert outcome["wrong_actions"] == []


# --- What it may read ---------------------------------------------------------------------


def test_the_script_is_written_from_the_runbooks_not_from_the_catalog() -> None:
    """Nothing under ocpp_ops/level1 imports the fault engine, the catalog or the
    evaluation side; and every symptom it has a rule for has its runbook in docs/."""
    forbidden = ("ocpp_ops.faults", "ocpp_ops.eval")
    modules = sorted((SRC / "level1").glob("*.py"))
    assert len(modules) >= 4
    for module in modules:
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert not name.startswith(forbidden), f"{module.name} imports {name}"
    assert set(RUNBOOKS) <= set(Symptom) - {Symptom.UNKNOWN}


def test_a_wrong_interval_before_the_first_heartbeat_after_a_boot_is_handed_over(
    tmp_path: Path,
) -> None:
    """A limit of the fixed rule, shown on purpose: 20 s after its boot the charger has
    sent no Heartbeat yet. The script cannot tell a value that somebody just changed from
    one the firmware did not keep, and does not guess."""
    fault = {"fault": "A1", "charger": "T-001", "at": 20, "params": {"value": 0}}
    outcome = _run(tmp_path, "too-early-to-tell", fault)
    assert outcome["result"] == "handed over by the script"
    assert outcome["incidents"]["handover"] == "recurrence" and _actions(outcome) == []
