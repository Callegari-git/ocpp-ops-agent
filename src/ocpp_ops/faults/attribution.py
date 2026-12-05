"""Whose is it? Which placed problem an incident belongs to, and which incident each action
of the CSMS log was made under.

Why: with one problem per charger, "the actions on its charger" were the problem's. With
two problems on one charger, a Reset made for one would count against the other; and with
a whole fleet, an action on a charger where nothing was placed belonged to nobody, and was
scored by nobody. The incident log is the link: every action of an operator's tool is made
under an incident (agent/operations.py), and an incident is about one charger, or one of
its connectors.

Ground truth: this reads the engine's placements. Never shown to the agent.
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from ocpp_ops.agent.guardrails import Kind
from ocpp_ops.agent.incidents import Event, Incident
from ocpp_ops.faults.engine import Placed
from ocpp_ops.faults.spec import Action

# An action as the CSMS log has it, and as an incident's record names it.
_KINDS = {
    "ChangeConfiguration": Kind.CHANGE_CONFIGURATION,
    "ChangeAvailability": Kind.CHANGE_AVAILABILITY,
    "UnlockConnector": Kind.UNLOCK_CONNECTOR,
    "Reset": Kind.RESET,
    "Reconciliation": Kind.CLOSE_TRANSACTION,
    "Escalation": Kind.ESCALATE,
}
BEGINNING = datetime.min.replace(tzinfo=UTC)


def owners(incident: Incident, placed: Sequence[Placed]) -> list[Placed]:
    """The placed problems an incident is about. The closest first:

    - an incident about a connector: the problem placed on that connector; if there is
      none, the charger's own problems (missing meter values show on whichever connector
      charges); if there is none either, the problems placed on its other connectors (a
      lost answer on one connector holds the charger's only CALL slot, and the meter
      samples of its neighbours arrive late: their incidents are that problem's doing,
      and an action taken there is a misdiagnosis of it, counted against it);
    - an incident about the whole charger: the charger's own problems; if there is none,
      every problem on its connectors (a connector's problem can show on the charger: a
      network outage placed on a connector's session takes the whole charger offline).

    Several symptoms of one problem are all its own (a lost StartTransaction answer first
    shows as missing meter values, then as a second transaction: two incidents, one cause).
    A problem that was not in place yet when the incident was opened cannot be its cause.
    Nothing left: the incident is about a charger where nothing was placed.
    """
    here = [
        p
        for p in placed
        if p.entry.charger == incident.charger_id
        and p.injected_at is not None
        and p.injected_at <= incident.opened_at
    ]
    whole_charger = [p for p in here if p.entry.connector is None]
    if incident.connector_id in (None, 0):
        return whole_charger or here
    on_it = [p for p in here if p.entry.connector == incident.connector_id]
    return on_it or whole_charger or here


@dataclass(frozen=True)
class _Made:
    """One action applied under an incident: asked at `proposed`, on record at `applied`."""

    incident: Incident
    kind: str
    proposed: datetime
    applied: datetime


def _made(incidents: Sequence[Incident]) -> list[_Made]:
    made = []
    for incident in incidents:
        proposed: dict[str, datetime] = {}
        for event in incident.events:
            name = event.details.get("action")
            if event.event == Event.ACTION_PROPOSED and not event.details["dry_run"]:
                proposed[name] = event.at
            elif event.event == Event.ACTION_APPLIED:
                made.append(_Made(incident, name, proposed.get(name, event.at), event.at))
    return sorted(made, key=lambda one: one.proposed)


@dataclass
class Attribution:
    """Every incident and every action of a run, given to the problems they are about."""

    # Per placed problem (by its position in the scenario).
    incidents: dict[int, list[Incident]] = field(default_factory=lambda: defaultdict(list))
    actions: dict[int, list[Action]] = field(default_factory=lambda: defaultdict(list))
    # Where nothing was placed: incidents on chargers with no problem (or none yet), and
    # the actions made there, with their charger. Each of those actions is a false positive.
    elsewhere_incidents: list[Incident] = field(default_factory=list)
    elsewhere_actions: list[tuple[str, Action]] = field(default_factory=list)


def attribute(
    placed: Sequence[Placed],
    actions_by_charger: Mapping[str, Sequence[Action]],
    incidents: Sequence[Incident] | None,
) -> Attribution:
    """`actions_by_charger`: the actions of the CSMS log, per charger, in log order.
    `incidents`: None when nobody kept an incident log; then, as before there was one, an
    action counts for every problem in place on its charger.

    An action belongs to the incident on that charger whose record has an action of the
    same kind asked before it and on record after it (an unanswered command is on record
    when its timeout ends). One with no such incident was not made through an operator's
    tool: it counts for every problem in place on its charger.
    """
    given = Attribution()
    position = {id(p): number for number, p in enumerate(placed)}
    owned: dict[str, list[Placed]] = {}
    for incident in incidents or []:
        owned[incident.id] = owners(incident, placed)
        for p in owned[incident.id]:
            given.incidents[position[id(p)]].append(incident)
        if not owned[incident.id]:
            given.elsewhere_incidents.append(incident)

    made, used = _made(incidents or []), set()
    for charger_id, actions in actions_by_charger.items():
        in_place = [p for p in placed if p.entry.charger == charger_id and p.injected_at]
        for action in actions:
            under = _incident_of(action, charger_id, made, used)
            if under is None:
                about = [p for p in in_place if p.injected_at and p.injected_at <= action.at]
            else:
                about = owned[under.id]
                action = replace(action, incident_id=under.id)  # on record with the action
            for p in about:
                given.actions[position[id(p)]].append(action)
            if not about:
                given.elsewhere_actions.append((charger_id, action))
    return given


def _incident_of(
    action: Action, charger_id: str, made: Sequence[_Made], used: set[int]
) -> Incident | None:
    kind = _KINDS[action.command]
    for number, one in enumerate(made):
        fits = one.incident.charger_id == charger_id and one.kind == kind
        if fits and number not in used and one.proposed <= action.at <= one.applied:
            used.add(number)
            return one.incident
    return None
