"""The incident log: what was seen, decided and done about each problem, one JSONL line per
event.

Append-only, and shared by every level: the detector opens incidents, the agent (and, in
week 4, the level-1 script) works them, a human takes over what is escalated. It is the
audit trail of every action, and what the next level reads at a handover.

The agent reads incident histories, so nothing here may name the simulator's own catalog:
symptom families are operator words, like the runbooks' titles.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, model_validator

from ocpp_ops.clock import Clock

# A symptom that comes back this soon after its incident was closed reopens that incident:
# the problem was not resolved, and whoever takes it must see what was already tried.
REOPEN_WITHIN = timedelta(hours=1)


class Symptom(StrEnum):
    """What an operator sees, one family per runbook (docs/runbooks/)."""

    HEARTBEAT = "heartbeat late or missing"
    FAULTED = "connector faulted"
    STUCK = "connector stuck"
    UNAVAILABLE = "connector unavailable"
    TRANSACTION = "transaction anomaly"
    METER = "meter values missing or wrong"
    UNKNOWN = "unknown symptom"


class Event(StrEnum):
    OPENED = "opened"
    RUNBOOK_CHOSEN = "runbook_chosen"
    EVIDENCE_READ = "evidence_read"
    ACTION_PROPOSED = "action_proposed"
    ACTION_APPROVED = "action_approved"  # by the approver (a human, or the simulated one)
    ACTION_REFUSED = "action_refused"  # by the approver
    ACTION_BLOCKED = "action_blocked"  # by a guardrail
    ACTION_APPLIED = "action_applied"
    VERIFICATION = "verification"
    ESCALATED = "escalated"
    CLOSED = "closed"
    REOPENED = "reopened"
    # The symptom of an incident a human already has was seen again (a new episode of an
    # intermittent problem): added as evidence, nobody is woken up for it.
    SYMPTOM_SEEN = "symptom_seen"


class Closure(StrEnum):
    """How an incident is closed (RB-00)."""

    RESOLVED = "resolved"
    ESCALATED = "escalated"
    NO_ACTION_NEEDED = "no action needed"


class Status(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    # Passed to a human without a conclusion (a loop limit, a model that refused, an error).
    HANDED_OVER = "handed over"


class EscalationCause(StrEnum):
    """Why an incident went to a human."""

    DECISION = "decision"  # whoever worked it decided to escalate, as a runbook says
    TURN_LIMIT = "turn limit"
    TOKEN_LIMIT = "token limit"
    TIME_LIMIT = "time limit"
    MODEL_REFUSAL = "model refusal"
    NO_CONCLUSION = "no conclusion"
    # A model request failed after its retries. Three kinds (model.ModelError): the API's
    # own passing failure (rate limit, overload, connection, timeout); the account refused
    # (no credit, a wrong or revoked key, a permission); or a request the API will not
    # accept, which is a failure of ours.
    MODEL_UNAVAILABLE = "model unavailable"
    ACCOUNT = "account failure"
    ERROR = "error"
    # The level-1 script hands over what is not a clear case for its fixed rules
    # (level1/script.py): to the agent when there is one behind it, else to a human.
    NO_RULE = "no rule"
    FAILED_VERIFICATION = "failed verification"
    RECURRENCE = "recurrence"
    AMBIGUITY = "ambiguity"


# Why the level-1 script hands an incident over: to the agent behind it, or to a human.
SCRIPT_HANDOVERS = frozenset(
    {
        EscalationCause.NO_RULE,
        EscalationCause.FAILED_VERIFICATION,
        EscalationCause.RECURRENCE,
        EscalationCause.AMBIGUITY,
    }
)

# The fields of `details`, per event: the schema of the log. Exactly these, no others.
DETAILS: Mapping[Event, frozenset[str]] = {
    Event.OPENED: frozenset({"symptom", "detail", "evidence", "threshold"}),
    Event.RUNBOOK_CHOSEN: frozenset({"runbook", "reason"}),
    Event.EVIDENCE_READ: frozenset({"tool", "arguments", "shown"}),
    Event.ACTION_PROPOSED: frozenset(
        {"action", "parameters", "reason", "dry_run", "needs_approval"}
    ),
    Event.ACTION_APPROVED: frozenset({"action", "approver"}),
    Event.ACTION_REFUSED: frozenset({"action", "approver"}),
    Event.ACTION_BLOCKED: frozenset({"action", "rule", "reason"}),
    Event.ACTION_APPLIED: frozenset({"action", "parameters", "answer"}),
    # `symptom_present`: whether monitoring still saw the incident's symptom at its last
    # look, as a fact next to the claim (`passed`).
    Event.VERIFICATION: frozenset({"checked", "passed", "waited_s", "symptom_present"}),
    Event.ESCALATED: frozenset({"cause", "family", "diagnosis", "usage"}),
    Event.CLOSED: frozenset({"outcome", "summary", "check_again_at", "usage"}),
    Event.REOPENED: frozenset({"reason", "previous_outcome"}),
    Event.SYMPTOM_SEEN: frozenset({"detail", "evidence"}),
}
# Events written through record(): the work between an opening and a closure.
_WORK = frozenset(DETAILS) - {
    Event.OPENED,
    Event.ESCALATED,
    Event.CLOSED,
    Event.REOPENED,
    Event.SYMPTOM_SEEN,
}


class IncidentEvent(BaseModel):
    """One line of the incident log."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    at: datetime  # by the run's clock
    incident_id: str
    seq: int  # 1, 2, 3... within the incident
    event: Event
    actor: str  # "detector", "agent:<model>", "script", "human", "system"
    charger_id: str
    connector_id: int | None  # None: the charger as a whole
    details: dict[str, Any]

    @model_validator(mode="after")
    def _details_fit_the_event(self) -> Self:
        expected = DETAILS[self.event]
        if set(self.details) != expected:
            raise ValueError(
                f"{self.event.value}: details must be exactly {sorted(expected)}, "
                f"got {sorted(self.details)}"
            )
        return self


@dataclass
class Incident:
    """One incident as it stands now: the log's lines, folded."""

    id: str
    charger_id: str
    connector_id: int | None
    symptom: Symptom
    opened_at: datetime
    status: Status = Status.OPEN
    outcome: Closure | None = None  # of the last closure
    # When it was last closed or handed over.
    closed_at: datetime | None = None
    # A follow-up asked at a "no action needed" closure: look again from then on.
    check_again_at: datetime | None = None
    events: list[IncidentEvent] = field(default_factory=list)

    @property
    def key(self) -> "Key":
        return (self.charger_id, self.connector_id, self.symptom)


# What makes two detections the same problem: charger, connector, symptom family.
Key = tuple[str, int | None, Symptom]


class IncidentStateError(Exception):
    """An event that does not fit the incident's state (e.g. an action on a closed one)."""


class IncidentLog:
    """Append-only JSONL file, plus the incidents folded in memory for the run.

    Written like the message log: synchronously, flushed at once, on the one asyncio thread.
    """

    def __init__(
        self, path: Path, now: Clock, listener: Callable[[IncidentEvent], None] | None = None
    ) -> None:
        """`listener`: called with each event once it is written (the operator console
        prints them)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._file = path.open("a", encoding="utf-8")
        self._now = now
        self._listener = listener
        self._incidents: dict[str, Incident] = {}

    def close_file(self) -> None:
        self._file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close_file()

    # --- Reading ---

    def get(self, incident_id: str) -> Incident:
        incident = self._incidents.get(incident_id)
        if incident is None:
            raise IncidentStateError(f"unknown incident {incident_id}")
        return incident

    def incidents(self) -> list[Incident]:
        """Every incident, oldest first."""
        return list(self._incidents.values())

    def for_charger(self, charger_id: str) -> list[Incident]:
        return [i for i in self._incidents.values() if i.charger_id == charger_id]

    def latest(self, key: Key) -> Incident | None:
        """The most recent incident for this charger, connector and symptom family."""
        same = [i for i in self._incidents.values() if i.key == key]
        return same[-1] if same else None

    # --- Writing ---

    def open(
        self,
        key: Key,
        detail: str,
        evidence: Mapping[str, Any],
        threshold: str,
        actor: str = "detector",
    ) -> Incident:
        charger_id, connector_id, symptom = key
        incident_id = f"INC-{len(self._incidents) + 1:04d}"
        incident = Incident(incident_id, charger_id, connector_id, symptom, self._now())
        self._incidents[incident_id] = incident
        self._write(
            incident,
            Event.OPENED,
            actor,
            symptom=symptom.value,
            detail=detail,
            evidence=dict(evidence),
            threshold=threshold,
        )
        return incident

    def reopen(self, incident_id: str, reason: str, actor: str = "detector") -> Incident:
        """The same incident again (same id, its history kept): the problem is back, or a
        follow-up is due."""
        incident = self.get(incident_id)
        if incident.status == Status.OPEN:
            raise IncidentStateError(f"{incident_id} is already open")
        previous = incident.outcome.value if incident.outcome else incident.status.value
        incident.status, incident.check_again_at = Status.OPEN, None
        self._write(incident, Event.REOPENED, actor, reason=reason, previous_outcome=previous)
        return incident

    def note_episode(
        self, incident_id: str, detail: str, evidence: Mapping[str, Any], actor: str = "detector"
    ) -> IncidentEvent:
        """A new episode of a symptom whose incident a human already has (escalated or
        handed over): one more line of evidence for them. The incident stays as it is."""
        incident = self.get(incident_id)
        if incident.status == Status.OPEN:
            raise IncidentStateError(f"{incident_id} is open: somebody is working it")
        return self._write(
            incident, Event.SYMPTOM_SEEN, actor, detail=detail, evidence=dict(evidence)
        )

    def record(self, incident_id: str, event: Event, actor: str, **details: Any) -> IncidentEvent:
        """One event of the work on an open incident (runbook chosen, evidence read, an
        action proposed / approved / refused / blocked / applied, a verification)."""
        if event not in _WORK:
            raise IncidentStateError(f"{event.value} has its own method")
        return self._write(self._open(incident_id), event, actor, **details)

    def escalate(self, incident_id: str, actor: str, family: str, diagnosis: str) -> IncidentEvent:
        """An escalation decided by whoever works the incident. It stays open until it is
        closed as escalated."""
        incident = self._open(incident_id)
        cause = EscalationCause.DECISION.value
        return self._write(
            incident,
            Event.ESCALATED,
            actor,
            cause=cause,
            family=family,
            diagnosis=diagnosis,
            usage={},  # of the work so far: reported once, at the closure that follows
        )

    def hand_over(
        self,
        incident_id: str,
        actor: str,
        cause: EscalationCause,
        summary: str,
        usage: Mapping[str, Any] | None = None,
    ) -> IncidentEvent:
        """Pass it to a human without a conclusion (a limit, a refusal, an error). Not a
        closure: nobody concluded anything. `usage`: what the work cost until then."""
        if cause == EscalationCause.DECISION:
            raise IncidentStateError("a decided escalation goes through escalate()")
        incident = self._open(incident_id)
        incident.status, incident.closed_at = Status.HANDED_OVER, self._now()
        incident.outcome = None
        return self._write(
            incident,
            Event.ESCALATED,
            actor,
            cause=cause.value,
            family=None,
            diagnosis=summary,
            usage=dict(usage or {}),
        )

    def close(
        self,
        incident_id: str,
        actor: str,
        outcome: Closure,
        summary: str,
        check_again_in: timedelta | None = None,
        usage: Mapping[str, Any] | None = None,
    ) -> IncidentEvent:
        """`check_again_in`: with "no action needed" only, look again after that long if the
        symptom is still there (e.g. when a maintenance window ends)."""
        incident = self._open(incident_id)
        if check_again_in is not None and outcome != Closure.NO_ACTION_NEEDED:
            raise IncidentStateError("check_again_in only goes with 'no action needed'")
        now = self._now()
        check_again_at = None if check_again_in is None else now + check_again_in
        incident.status, incident.outcome = Status.CLOSED, outcome
        incident.closed_at, incident.check_again_at = now, check_again_at
        return self._write(
            incident,
            Event.CLOSED,
            actor,
            outcome=outcome.value,
            summary=summary,
            check_again_at=None if check_again_at is None else check_again_at.isoformat(),
            usage=dict(usage or {}),
        )

    def _open(self, incident_id: str) -> Incident:
        incident = self.get(incident_id)
        if incident.status != Status.OPEN:
            raise IncidentStateError(f"{incident_id} is {incident.status.value}, not open")
        return incident

    def _write(self, incident: Incident, event: Event, actor: str, **details: Any) -> IncidentEvent:
        line = IncidentEvent(
            at=self._now(),
            incident_id=incident.id,
            seq=len(incident.events) + 1,
            event=event,
            actor=actor,
            charger_id=incident.charger_id,
            connector_id=incident.connector_id,
            details=details,
        )
        incident.events.append(line)
        self._file.write(line.model_dump_json() + "\n")
        self._file.flush()
        if self._listener is not None:
            self._listener(line)
        return line


def read_incident_log(path: Path) -> list[IncidentEvent]:
    """Every line of an incident log, in order (for the evaluation)."""
    with path.open(encoding="utf-8") as lines:
        return [IncidentEvent.model_validate_json(line) for line in lines]


def fold(events: Sequence[IncidentEvent]) -> list[Incident]:
    """The incidents a log's lines describe, as they stand after the last line. What
    IncidentLog keeps in memory during a run, rebuilt from the file (for the evaluation)."""
    incidents: dict[str, Incident] = {}
    for event in events:
        details = event.details
        if event.event == Event.OPENED:
            incidents[event.incident_id] = Incident(
                event.incident_id,
                event.charger_id,
                event.connector_id,
                Symptom(details["symptom"]),
                event.at,
            )
        incident = incidents[event.incident_id]
        incident.events.append(event)
        if event.event == Event.REOPENED:
            incident.status, incident.check_again_at = Status.OPEN, None
        elif event.event == Event.CLOSED:
            incident.status, incident.outcome = Status.CLOSED, Closure(details["outcome"])
            incident.closed_at = event.at
            again = details["check_again_at"]
            incident.check_again_at = None if again is None else datetime.fromisoformat(again)
        elif event.event == Event.ESCALATED and details["cause"] != EscalationCause.DECISION:
            incident.status, incident.outcome = Status.HANDED_OVER, None
            incident.closed_at = event.at
    return list(incidents.values())


# --- The reopen rule ----------------------------------------------------------------------


class Step(StrEnum):
    """What to do with a symptom that is detected."""

    OPEN = "open"  # a new incident
    REOPEN = "reopen"  # the previous one, with its history
    NOTE = "note"  # add the episode to the previous one as evidence, wake nobody
    SUPPRESS = "suppress"  # nothing: it is being handled, or was handed over


def on_symptom(previous: Incident | None, now: datetime, cleared_since: bool) -> Step:
    """`previous`: the latest incident with the symptom's key. `cleared_since`: the symptom
    was seen gone at least once since that incident was closed or handed over.

    - Open: somebody is on it.
    - Resolved, and it is there again within the hour: it was not resolved. Reopen.
    - Escalated or handed over: a human has it. Nothing while the symptom lasts. A new
      episode (gone, then back: an intermittent problem) is added to the incident as
      evidence, without waking anybody: for as long as the escalation stands (closed as
      escalated: a technician is asked for, and an intermittent fault keeps flapping
      until one comes; reopening it would undo a justified escalation); for an hour after
      a handover without a conclusion, which then reopens it.
    - No action needed: nothing while the symptom lasts, until the follow-up asked at the
      closure (check_again_at) is due.
    - Resolved or no action needed, gone, then back: a recurrence. Within the hour,
      reopen; later, a new incident.
    """
    if previous is None:
        return Step.OPEN
    if previous.status == Status.OPEN:
        return Step.SUPPRESS
    assert previous.closed_at is not None  # closed or handed over
    recent = now - previous.closed_at <= REOPEN_WITHIN
    with_a_human = previous.status == Status.HANDED_OVER or previous.outcome == Closure.ESCALATED
    if with_a_human:
        if not cleared_since:
            return Step.SUPPRESS
        escalation_stands = previous.outcome == Closure.ESCALATED
        return Step.NOTE if escalation_stands or recent else Step.REOPEN
    if cleared_since or previous.outcome == Closure.RESOLVED:
        return Step.REOPEN if recent else Step.OPEN
    if previous.check_again_at is not None and now >= previous.check_again_at:
        return Step.REOPEN
    return Step.SUPPRESS


def handed_over_by_script(incident: Incident) -> bool:
    """Did the level-1 script already give this incident up? Then it is the next level's
    from there on, whenever it comes back."""
    return any(
        event.event == Event.ESCALATED and event.details["cause"] in SCRIPT_HANDOVERS
        for event in incident.events
    )
