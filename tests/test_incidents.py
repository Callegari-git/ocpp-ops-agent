"""The incident log: its schema, the file, the state of an incident, and the reopen rule."""

import json
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from ground_truth_guard import ground_truth_in
from ocpp_ops.agent.incidents import (
    DETAILS,
    Closure,
    EscalationCause,
    Event,
    Incident,
    IncidentEvent,
    IncidentLog,
    IncidentStateError,
    Key,
    Status,
    Step,
    Symptom,
    fold,
    on_symptom,
    read_incident_log,
)
from ocpp_ops.virtual_time import FakeClock

KEY: Key = ("CP_1", 2, Symptom.UNAVAILABLE)
AGENT = "agent:test"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def log(tmp_path: Path, clock: FakeClock) -> IncidentLog:
    return IncidentLog(tmp_path / "incidents.jsonl", clock)


def _open(log: IncidentLog, key: Key = KEY) -> Incident:
    evidence = {"status": "Unavailable", "for_s": 130}
    return log.open(key, "connector 2 Unavailable for 130 s", evidence, "more than 120 s")


# --- Schema and file ----------------------------------------------------------------------


def test_one_line_per_event_with_the_common_fields(log: IncidentLog, clock: FakeClock) -> None:
    incident = _open(log)
    clock.advance(5)
    log.record(incident.id, Event.RUNBOOK_CHOSEN, AGENT, runbook="RB-04", reason="Unavailable")

    lines = [json.loads(line) for line in log.path.read_text().splitlines()]
    assert [(line["incident_id"], line["seq"], line["event"]) for line in lines] == [
        ("INC-0001", 1, "opened"),
        ("INC-0001", 2, "runbook_chosen"),
    ]
    assert lines[0] | {"at": None} == {
        "at": None,
        "incident_id": "INC-0001",
        "seq": 1,
        "event": "opened",
        "actor": "detector",
        "charger_id": "CP_1",
        "connector_id": 2,
        "details": {
            "symptom": "connector unavailable",
            "detail": "connector 2 Unavailable for 130 s",
            "evidence": {"status": "Unavailable", "for_s": 130},
            "threshold": "more than 120 s",
        },
    }
    assert lines[1]["actor"] == AGENT
    # The file reads back as the same events, in order.
    assert read_incident_log(log.path) == incident.events


def test_every_event_type_has_its_fields_and_only_those(log: IncidentLog) -> None:
    incident = _open(log)
    with pytest.raises(ValidationError, match="details must be exactly"):
        log.record(incident.id, Event.RUNBOOK_CHOSEN, AGENT, runbook="RB-04")  # no reason
    with pytest.raises(ValidationError, match="details must be exactly"):
        log.record(incident.id, Event.RUNBOOK_CHOSEN, AGENT, runbook="RB-04", reason="x", extra="y")
    assert set(DETAILS) == set(Event)  # no event without a schema
    assert len(incident.events) == 1  # nothing was written for the refused ones
    assert len(log.path.read_text().splitlines()) == 1


def test_the_file_only_grows(log: IncidentLog, tmp_path: Path, clock: FakeClock) -> None:
    incident = _open(log)
    first_line = log.path.read_text()
    log.close(incident.id, AGENT, Closure.NO_ACTION_NEEDED, "window still running")
    log.reopen(incident.id, "still Unavailable")
    assert log.path.read_text().startswith(first_line)
    assert [e.seq for e in incident.events] == [1, 2, 3]
    # Another log on the same file appends after what is there.
    log.close_file()
    with IncidentLog(log.path, clock) as again:
        _open(again)
    assert len(log.path.read_text().splitlines()) == 4


def test_incident_ids_count_up_and_keys_are_looked_up(log: IncidentLog) -> None:
    first = _open(log)
    other: Key = ("CP_1", 1, Symptom.FAULTED)
    second = _open(log, other)
    assert (first.id, second.id) == ("INC-0001", "INC-0002")
    assert log.latest(KEY) is first and log.latest(other) is second
    assert log.latest(("CP_2", 2, Symptom.UNAVAILABLE)) is None
    assert log.for_charger("CP_1") == [first, second]
    with pytest.raises(IncidentStateError, match="unknown incident"):
        log.get("INC-0099")


# --- The state of an incident -------------------------------------------------------------


def test_closing_and_what_a_closed_incident_refuses(log: IncidentLog, clock: FakeClock) -> None:
    incident = _open(log)
    clock.advance(60)
    usage = {"turns": 4, "tokens": 31_000}
    log.close(incident.id, AGENT, Closure.RESOLVED, "back in service", usage=usage)

    assert (incident.status, incident.outcome) == (Status.CLOSED, Closure.RESOLVED)
    assert incident.closed_at == clock()
    assert incident.events[-1].details == {
        "outcome": "resolved",
        "summary": "back in service",
        "check_again_at": None,
        "usage": usage,
    }
    # Nothing is recorded on a closed incident: reopen it first.
    with pytest.raises(IncidentStateError, match="is closed, not open"):
        log.record(incident.id, Event.RUNBOOK_CHOSEN, AGENT, runbook="RB-04", reason="x")
    with pytest.raises(IncidentStateError, match="is closed, not open"):
        log.close(incident.id, AGENT, Closure.RESOLVED, "again")


def test_a_follow_up_only_goes_with_no_action_needed(log: IncidentLog, clock: FakeClock) -> None:
    incident = _open(log)
    with pytest.raises(IncidentStateError, match="only goes with"):
        log.close(incident.id, AGENT, Closure.RESOLVED, "x", check_again_in=timedelta(minutes=5))
    log.close(incident.id, AGENT, Closure.NO_ACTION_NEEDED, "planned work", timedelta(minutes=5))
    assert incident.check_again_at == clock() + timedelta(minutes=5)
    assert incident.events[-1].details["check_again_at"] == incident.check_again_at.isoformat()


def test_an_escalation_is_closed_as_escalated_a_handover_is_not_a_closure(
    log: IncidentLog,
) -> None:
    decided = _open(log)
    log.escalate(decided.id, AGENT, "connector hardware failure", "GroundFailure for 20 min")
    assert decided.status == Status.OPEN  # until it is closed
    log.close(decided.id, AGENT, Closure.ESCALATED, "technician needed")
    assert decided.events[-2].details == {
        "cause": "decision",
        "family": "connector hardware failure",
        "diagnosis": "GroundFailure for 20 min",
        "usage": {},
    }

    limited = _open(log, ("CP_2", None, Symptom.HEARTBEAT))
    spent = {"turns": 15, "tokens": 120_000}
    log.hand_over(
        limited.id, "system", EscalationCause.TURN_LIMIT, "15 turns, no conclusion", spent
    )
    assert (limited.status, limited.outcome) == (Status.HANDED_OVER, None)
    assert [e.event for e in limited.events] == [Event.OPENED, Event.ESCALATED]  # no "closed"
    assert limited.events[-1].details == {
        "cause": "turn limit",
        "family": None,
        "diagnosis": "15 turns, no conclusion",
        "usage": spent,
    }
    with pytest.raises(IncidentStateError, match="goes through escalate"):
        log.hand_over(decided.id, "system", EscalationCause.DECISION, "x")


def test_reopening_keeps_the_id_and_the_history(log: IncidentLog) -> None:
    incident = _open(log)
    with pytest.raises(IncidentStateError, match="already open"):
        log.reopen(incident.id, "x")
    log.close(incident.id, AGENT, Closure.RESOLVED, "fixed")
    reopened = log.reopen(incident.id, "Unavailable again after 4 min")

    assert reopened is incident and incident.status == Status.OPEN
    assert [e.event for e in incident.events] == [Event.OPENED, Event.CLOSED, Event.REOPENED]
    assert incident.events[-1].details == {
        "reason": "Unavailable again after 4 min",
        "previous_outcome": "resolved",
    }
    assert len(log.incidents()) == 1


def test_an_episode_is_added_to_an_incident_a_human_has(log: IncidentLog) -> None:
    incident = _open(log)
    with pytest.raises(IncidentStateError, match="somebody is working it"):
        log.note_episode(incident.id, "again", {})
    log.escalate(incident.id, AGENT, "intermittent connector failure", "2 episodes")
    log.close(incident.id, AGENT, Closure.ESCALATED, "technician needed")

    log.note_episode(incident.id, "connector 2 Faulted (GroundFailure)", {"status": "Faulted"})
    assert (incident.status, incident.outcome) == (Status.CLOSED, Closure.ESCALATED)  # unchanged
    assert incident.events[-1].event == Event.SYMPTOM_SEEN
    assert incident.events[-1].actor == "detector"
    assert incident.events[-1].details == {
        "detail": "connector 2 Faulted (GroundFailure)",
        "evidence": {"status": "Faulted"},
    }


def test_the_file_folds_back_into_the_same_incidents(log: IncidentLog, clock: FakeClock) -> None:
    """The evaluation reads the file, not the run's memory: both must tell the same story."""
    resolved = _open(log)
    clock.advance(30)
    log.close(resolved.id, AGENT, Closure.RESOLVED, "fixed")
    log.reopen(resolved.id, "back")
    planned = _open(log, ("CP_2", 1, Symptom.UNAVAILABLE))
    log.close(planned.id, AGENT, Closure.NO_ACTION_NEEDED, "planned", timedelta(minutes=30))
    escalated = _open(log, ("CP_3", 2, Symptom.FAULTED))
    log.escalate(escalated.id, AGENT, "connector hardware failure", "GroundFailure")
    log.close(escalated.id, AGENT, Closure.ESCALATED, "technician")
    log.note_episode(escalated.id, "again", {})
    limited = _open(log, ("CP_4", None, Symptom.HEARTBEAT))
    log.hand_over(limited.id, "system", EscalationCause.TOKEN_LIMIT, "out of budget")

    assert fold(read_incident_log(log.path)) == log.incidents()


def test_a_listener_hears_every_event(tmp_path: Path, clock: FakeClock) -> None:
    heard: list[str] = []
    with IncidentLog(tmp_path / "heard.jsonl", clock, lambda e: heard.append(e.event.value)) as log:
        incident = _open(log)
        log.close(incident.id, AGENT, Closure.NO_ACTION_NEEDED, "nothing wrong")
    assert heard == ["opened", "closed"]


def test_record_is_for_the_work_events_only(log: IncidentLog) -> None:
    incident = _open(log)
    for event in (
        Event.OPENED,
        Event.ESCALATED,
        Event.CLOSED,
        Event.REOPENED,
        Event.SYMPTOM_SEEN,
    ):
        with pytest.raises(IncidentStateError, match="has its own method"):
            log.record(incident.id, event, AGENT)


def test_an_event_cannot_be_changed_once_written(log: IncidentLog) -> None:
    event = _open(log).events[0]
    with pytest.raises(ValidationError):
        event.seq = 7  # type: ignore[misc]
    assert isinstance(event, IncidentEvent)


# --- The reopen rule ----------------------------------------------------------------------

HOUR = timedelta(hours=1)


def _closed(
    log: IncidentLog, outcome: Closure, check_again_in: timedelta | None = None
) -> Incident:
    incident = _open(log)
    log.close(incident.id, AGENT, outcome, "summary", check_again_in)
    return incident


def test_no_previous_incident_opens_one_and_an_open_one_suppresses(
    log: IncidentLog, clock: FakeClock
) -> None:
    assert on_symptom(None, clock(), cleared_since=False) == Step.OPEN
    assert on_symptom(_open(log), clock(), cleared_since=False) == Step.SUPPRESS


def test_resolved_then_back_within_the_hour_reopens(log: IncidentLog, clock: FakeClock) -> None:
    incident = _closed(log, Closure.RESOLVED)
    closed_at = clock()
    # Whether or not it was seen gone in between: it is there again, so it was not resolved.
    assert (
        on_symptom(incident, closed_at + timedelta(minutes=5), cleared_since=False) == Step.REOPEN
    )
    assert on_symptom(incident, closed_at + HOUR, cleared_since=True) == Step.REOPEN
    # Later than that, it is a new incident.
    later = closed_at + HOUR + timedelta(seconds=1)
    assert on_symptom(incident, later, cleared_since=True) == Step.OPEN


@pytest.mark.parametrize("handed_over", [False, True], ids=["escalated", "handed over"])
def test_a_human_has_it_nothing_while_the_symptom_lasts(
    log: IncidentLog, clock: FakeClock, handed_over: bool
) -> None:
    if handed_over:
        incident = _open(log)
        log.hand_over(incident.id, "system", EscalationCause.TIME_LIMIT, "10 min")
    else:
        incident = _closed(log, Closure.ESCALATED)
    closed_at = clock()

    assert on_symptom(incident, closed_at + 3 * HOUR, cleared_since=False) == Step.SUPPRESS
    # Gone, then back (e.g. a connector that flaps): one more line of evidence on the
    # incident, and nobody is woken up. For as long as the escalation stands; after a
    # handover without a conclusion, for an hour, then it reopens it.
    assert on_symptom(incident, closed_at + timedelta(minutes=9), cleared_since=True) == Step.NOTE
    assert on_symptom(incident, closed_at + HOUR, cleared_since=True) == Step.NOTE
    after_the_hour = Step.REOPEN if handed_over else Step.NOTE
    later = closed_at + HOUR + timedelta(seconds=1)
    assert on_symptom(incident, later, cleared_since=True) == after_the_hour
    assert on_symptom(incident, closed_at + 30 * HOUR, cleared_since=True) == after_the_hour


def test_no_action_needed_waits_for_its_follow_up(log: IncidentLog, clock: FakeClock) -> None:
    incident = _closed(log, Closure.NO_ACTION_NEEDED, check_again_in=3 * HOUR)
    closed_at = clock()
    assert on_symptom(incident, closed_at + 2 * HOUR, cleared_since=False) == Step.SUPPRESS
    # The follow-up is due and the symptom has lasted: the same incident, even hours later.
    assert on_symptom(incident, closed_at + 3 * HOUR, cleared_since=False) == Step.REOPEN


def test_no_action_needed_without_a_follow_up(log: IncidentLog, clock: FakeClock) -> None:
    incident = _closed(log, Closure.NO_ACTION_NEEDED)
    closed_at = clock()
    assert on_symptom(incident, closed_at + 5 * HOUR, cleared_since=False) == Step.SUPPRESS
    assert (
        on_symptom(incident, closed_at + timedelta(minutes=30), cleared_since=True) == Step.REOPEN
    )
    assert on_symptom(incident, closed_at + 2 * HOUR, cleared_since=True) == Step.OPEN


# --- Ground truth -------------------------------------------------------------------------


def test_the_log_vocabulary_names_nothing_of_the_catalog() -> None:
    """The agent reads incident histories: symptom families, event names, closures and
    handover causes are operator words."""
    for words in (Symptom, Event, Closure, Status, EscalationCause):
        for word in words:
            assert ground_truth_in(word.value) == [], word
    assert ground_truth_in(" ".join(sorted(set().union(*DETAILS.values())))) == []
