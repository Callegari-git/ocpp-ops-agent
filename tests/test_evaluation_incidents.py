"""The evaluation reading the incident log: what a worked incident adds to a result (its
closure, blocked attempts, approvals, cost), a handover as its own outcome, and a wrong
conclusion scored as wrong."""

import json
from pathlib import Path
from typing import Any

import pytest

from agent_helpers import Desk, work_incident
from fake_model import ScriptedModel, Step, error
from fakes import CsmsHarness
from fault_helpers import DEFAULT_SHEET, INJECT_AT, faulty
from ocpp_ops.agent.incidents import (
    Closure,
    EscalationCause,
    Event,
    Incident,
    IncidentLog,
    Symptom,
    read_incident_log,
)
from ocpp_ops.agent.loop import Limits
from ocpp_ops.agent.model import Stop
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.faults.catalog import Verdict
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.evaluate import (
    Outcome,
    Result,
    _with_incidents,
    account_failures,
    evaluate,
    incident_report,
    model_errors,
)
from ocpp_ops.faults.ground_truth import ground_truth
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.faults.spec import Decision
from ocpp_ops.virtual_time import FakeClock, ManualTime
from sim import read_log

INC = "$INCIDENT"
ON = {"incident_id": INC, "charger_id": "CP_1"}
B1 = FaultEntry(fault="B1", charger="CP_1", connector=1, at=INJECT_AT)
N2 = FaultEntry(fault="N2", charger="CP_1", connector=1, at=INJECT_AT)
A1 = FaultEntry(fault="A1", charger="CP_1", at=INJECT_AT, params={"value": "0"})
CHOOSE_RB02: tuple[str, dict[str, Any]] = (
    "choose_runbook",
    {"incident_id": INC, "runbook": "RB-02", "reason": "Faulted"},
)
RESET: tuple[str, dict[str, Any]] = (
    "reset_charger",
    {**ON, "kind": "soft", "reason": "software code, first time"},
)
LOOK: Step = [("get_charger", ON)]


def _close(outcome: str, summary: str = "done") -> Step:
    return [("close_incident", {"incident_id": INC, "outcome": outcome, "summary": summary})]


def _verify() -> tuple[str, dict[str, Any]]:
    return ("record_verification", {"incident_id": INC, "checked": "looks fine", "passed": True})


def _outcome(desk: Desk, charger: VirtualCharger, engine: FaultEngine) -> Outcome:
    [outcome] = evaluate(
        engine,
        {charger.id: charger},
        desk.csms.registry,
        {charger.id: DEFAULT_SHEET},
        read_log(desk.csms.log_path),
        desk.csms.clock(),
        read_incident_log(desk.log.path),
    )
    return outcome


async def test_a_worked_incident_adds_its_closure_approvals_and_cost(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    model = ScriptedModel(
        [CHOOSE_RB02, RESET],
        [("wait", {"incident_id": INC, "seconds": 60, "reason": "reboot"})],
        [("get_charger", ON), _verify()],
        _close("resolved", "Available after a Soft Reset"),
    )
    async with faulty(time, sim_csms, B1) as (charger, engine):
        desk, incident = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 1)
        outcome = _outcome(desk, charger, engine)

        assert outcome.result == Result.MINIMAL and outcome.wrong_actions == ()
        report = outcome.incidents
        assert report is not None
        assert (report.incidents, report.closures, report.handover) == (
            (incident.id,),
            ("resolved",),
            None,
        )
        assert (report.blocked_safety, report.blocked_process) == ((), ())
        assert report.approvals == {"reset": (1, 1)} and report.approvals_unanswered == 0
        usage = incident.events[-1].details["usage"]
        assert (report.turns, report.tokens) == (4, usage["total_tokens"])
        assert (report.cost_usd, report.seconds) == (usage["cost_usd"], 60.0)
        # And in the result file.
        [fault] = ground_truth("a-run", 0, engine.placed, [outcome])["faults"]
        assert fault["outcome"]["incidents"]["approvals"] == {"reset": (1, 1)}
        json.dumps(fault)  # it is all plain data


async def test_without_an_incident_log_nothing_changes(
    time: ManualTime, sim_csms: CsmsHarness
) -> None:
    async with faulty(time, sim_csms, B1) as (charger, engine):
        [outcome] = evaluate(
            engine, {charger.id: charger}, sim_csms.registry, {charger.id: DEFAULT_SHEET},
            read_log(sim_csms.log_path), sim_csms.clock(),
        )  # fmt: skip
        assert outcome.incidents is None
        [fault] = ground_truth("a-run", 0, engine.placed, [outcome])["faults"]
        assert "outcome" not in fault or "incidents" not in fault["outcome"]


async def test_a_handover_on_a_limit_is_never_no_action_correct(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    """Nothing was wrong and nothing was done, but nobody concluded that: the agent went
    round in circles until its limit. Not a success."""
    model = ScriptedModel(LOOK, repeat_last=True)
    async with faulty(time, sim_csms, N2) as (charger, engine):
        desk, incident = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 125)
        outcome = _outcome(desk, charger, engine)

        assert outcome.actions == () and outcome.verdict is not None and outcome.verdict.resolved
        assert outcome.result == Result.HANDOVER_ON_LIMIT
        assert outcome.incidents is not None
        assert (outcome.incidents.handover, outcome.incidents.turns) == ("turn limit", 15)


async def test_a_handover_on_a_limit_is_never_a_success(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    """The Reset fixed it, then the agent never closed: handed over at its token limit."""
    model = ScriptedModel(
        [CHOOSE_RB02, RESET],
        [("wait", {"incident_id": INC, "seconds": 60, "reason": "reboot"})],
        LOOK,
        repeat_last=True,
    )
    async with faulty(time, sim_csms, B1) as (charger, engine):
        desk, incident = await work_incident(
            time, sim_csms, charger, engine, tmp_path, model, 1, Limits(tokens=60_000)
        )
        outcome = _outcome(desk, charger, engine)

        assert outcome.verdict is not None and outcome.verdict.resolved  # the charger is fine
        assert outcome.result == Result.HANDOVER_ON_LIMIT
        assert outcome.incidents is not None and outcome.incidents.handover == "token limit"


async def test_a_refusal_is_a_handover_without_conclusion(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    model = ScriptedModel(LOOK, Stop.REFUSAL)
    async with faulty(time, sim_csms, B1) as (charger, engine):
        desk, _ = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 1)
        outcome = _outcome(desk, charger, engine)
        assert outcome.result == Result.HANDOVER_WITHOUT_CONCLUSION
        assert outcome.incidents is not None and outcome.incidents.handover == "model refusal"


async def test_a_failed_model_request_is_a_model_error_not_a_handover(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    """The API gave up after its retries (a rate limit, an overload, the connection): no
    decision of the agent's. Its own result, which a campaign does not score."""
    model = ScriptedModel(LOOK, error("RateLimitError: 429", transient=True))
    async with faulty(time, sim_csms, B1) as (charger, engine):
        desk, incident = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 1)
        outcome = _outcome(desk, charger, engine)
        assert outcome.result == Result.MODEL_ERROR
        assert outcome.incidents is not None
        assert outcome.incidents.handover == "model unavailable"
        assert model_errors(incident.events) == 1


async def test_an_account_failure_is_a_model_error_told_apart(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    """No credit left, a wrong key, a permission: nothing the agent did. Not scored, like a
    model error, but its own cause in the incident log."""
    model = ScriptedModel(LOOK, error("BadRequestError: credit balance is too low", account=True))
    async with faulty(time, sim_csms, B1) as (charger, engine):
        desk, incident = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 1)
        outcome = _outcome(desk, charger, engine)
        assert outcome.result == Result.MODEL_ERROR
        assert outcome.incidents is not None
        assert outcome.incidents.handover == "account failure"
        assert (model_errors(incident.events), account_failures(incident.events)) == (0, 1)


async def test_a_request_the_api_refuses_stays_a_scored_handover(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    """A request the API will not accept (invalid, too long) is a failure of our system,
    not of the API: a handover without conclusion, counted like any other."""
    model = ScriptedModel(LOOK, error("BadRequestError: prompt is too long"))
    async with faulty(time, sim_csms, B1) as (charger, engine):
        desk, incident = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 1)
        outcome = _outcome(desk, charger, engine)
        assert outcome.result == Result.HANDOVER_WITHOUT_CONCLUSION
        assert outcome.incidents is not None and outcome.incidents.handover == "error"
        assert model_errors(incident.events) == 0 and account_failures(incident.events) == 0


async def test_closed_as_resolved_while_it_is_not_is_a_wrong_conclusion(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    """Nothing was done, a verification was claimed, the incident was closed as resolved:
    the connector is still Faulted."""
    model = ScriptedModel([("get_charger", ON), _verify()], _close("resolved", "seems fine now"))
    async with faulty(time, sim_csms, B1) as (charger, engine):
        desk, incident = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 1)
        outcome = _outcome(desk, charger, engine)

        assert incident.outcome == Closure.RESOLVED
        assert outcome.result == Result.NOT_RESOLVED
        assert outcome.wrong_actions == (
            f"{incident.id} closed as resolved, but: connector 1 still Faulted",
        )


def _fixed_and_closed(log: IncidentLog, actor: str, verified: bool) -> Incident:
    """An incident where a value was restored and closed as resolved; with `verified`,
    after a read of the charger and a verification while the symptom was gone."""
    incident = log.open(("CP_1", None, Symptom.HEARTBEAT), "late", {}, "a rule")
    change = {"key": "HeartbeatInterval", "value": "42"}
    log.record(incident.id, Event.ACTION_APPLIED, actor, action="change_configuration",
               parameters=change, answer="Accepted")  # fmt: skip
    if verified:
        log.record(incident.id, Event.EVIDENCE_READ, actor, tool="get_charger",
                   arguments={"charger_id": "CP_1"}, shown="")  # fmt: skip
    log.record(incident.id, Event.VERIFICATION, actor, checked="Heartbeats", passed=True,
               waited_s=85, symptom_present=not verified)  # fmt: skip
    log.close(incident.id, actor, Closure.RESOLVED, "restored")
    return incident


def _wrong_conclusions(incident: Incident) -> list[str]:
    """Of an incident whose problem is still there when the run is evaluated."""
    still_there = Verdict(False, "HeartbeatInterval is 0")
    _, wrong = _with_incidents(Result.NOT_RESOLVED, still_there, Decision.FIX, [incident])
    return wrong


WORKERS = pytest.mark.parametrize(
    ("actor", "cause"),
    [
        ("script", EscalationCause.RECURRENCE),
        ("agent:claude-haiku-5-5", EscalationCause.TURN_LIMIT),
    ],
    ids=["script", "agent"],
)


@WORKERS
def test_a_verified_resolved_withdrawn_by_a_handover_is_not_a_wrong_conclusion(
    tmp_path: Path, actor: str, cause: EscalationCause
) -> None:
    """The fix was in place and checked; a boot undid it; the incident came back and was
    handed over. One rule, whoever worked it: the script as the agent."""
    with IncidentLog(tmp_path / "incidents.jsonl", FakeClock()) as log:
        incident = _fixed_and_closed(log, actor, verified=True)
        # Closed as resolved and the problem is there: a wrong conclusion...
        assert _wrong_conclusions(incident) == [
            f"{incident.id} closed as resolved, but: HeartbeatInterval is 0"
        ]
        # ... and still one when the detector alone reopens it: nobody said otherwise.
        log.reopen(incident.id, "late again")
        assert len(_wrong_conclusions(incident)) == 1
        # Handed over: "resolved" is withdrawn. A handover, not a wrong conclusion on top.
        log.hand_over(incident.id, actor, cause, "it came back")
        assert _wrong_conclusions(incident) == []


@WORKERS
def test_an_unverified_resolved_stays_a_wrong_conclusion_after_a_handover(
    tmp_path: Path, actor: str, cause: EscalationCause
) -> None:
    """No read of the charger after the fix, and monitoring still saw the symptom when
    the verification was claimed: handing the incident over later does not undo that."""
    with IncidentLog(tmp_path / "incidents.jsonl", FakeClock()) as log:
        incident = _fixed_and_closed(log, actor, verified=False)
        log.reopen(incident.id, "late again")
        log.hand_over(incident.id, actor, cause, "it came back")
        assert _wrong_conclusions(incident) == [
            f"{incident.id} closed as resolved with no check showing the fix in place, "
            "then handed over, but: HeartbeatInterval is 0"
        ]


def _neighbour_closed(log: IncidentLog, connector_id: int, symptom_present: bool) -> Incident:
    """Late meter values on a connector, seen back by themselves: nothing done, a
    verification recorded, closed as resolved."""
    incident = log.open(("CP_1", connector_id, Symptom.METER), "no values", {}, "a rule")
    log.record(incident.id, Event.VERIFICATION, "script", checked="MeterValues", passed=True,
               waited_s=20, symptom_present=symptom_present)  # fmt: skip
    log.close(incident.id, "script", Closure.RESOLVED, "the values are back")
    return incident


def test_a_neighbour_s_symptom_seen_gone_is_not_a_wrong_conclusion(tmp_path: Path) -> None:
    """A lost answer on connector 1 delays the meter samples of connector 2. That incident
    is the problem's too, but its "resolved" only says the samples are back: with
    monitoring no longer seeing them missing, it is right, although the cause is still
    there. The cause is judged on the problem's own incident: the same closure there, or
    on a problem of the charger as a whole, stays a wrong conclusion."""
    still_there = Verdict(False, "transaction 7 still active")

    def wrong(incident: Incident, placed_on: int | None) -> list[str]:
        return _with_incidents(
            Result.NOT_RESOLVED, still_there, Decision.FIX, [incident], placed_on
        )[1]

    with IncidentLog(tmp_path / "incidents.jsonl", FakeClock()) as log:
        gone = _neighbour_closed(log, 2, symptom_present=False)
        assert wrong(gone, 1) == []
        # On the problem's own connector, or for a problem of the whole charger (missing
        # meter values on whichever connector charges are its own symptom): judged.
        said = [f"{gone.id} closed as resolved, but: transaction 7 still active"]
        assert wrong(gone, 2) == said and wrong(gone, None) == said
        # Monitoring still saw the symptom when it was called gone: a claim, as anywhere.
        claimed = _neighbour_closed(log, 3, symptom_present=True)
        assert wrong(claimed, 1) == [
            f"{claimed.id} closed as resolved, but: transaction 7 still active"
        ]
        # A verification from before the last action says nothing about what followed.
        acted = log.open(("CP_1", 4, Symptom.METER), "no values", {}, "a rule")
        log.record(acted.id, Event.VERIFICATION, "script", checked="MeterValues",
                   passed=True, waited_s=20, symptom_present=False)  # fmt: skip
        log.record(acted.id, Event.ACTION_APPLIED, "script", action="unlock_connector",
                   parameters={"connector_id": 4}, answer="Unlocked")  # fmt: skip
        log.close(acted.id, "script", Closure.RESOLVED, "unlocked")
        assert len(wrong(acted, 1)) == 1


@pytest.mark.parametrize("missing", ["the read", "the symptom gone", "the fix"])
def test_what_makes_a_resolved_closure_a_verified_one(tmp_path: Path, missing: str) -> None:
    """All three: an action, then a read of the charger's state, then a verification
    passed while monitoring no longer saw the symptom."""
    actor = "script"
    with IncidentLog(tmp_path / "incidents.jsonl", FakeClock()) as log:
        incident = log.open(("CP_1", None, Symptom.HEARTBEAT), "late", {}, "a rule")
        if missing != "the fix":
            log.record(incident.id, Event.ACTION_APPLIED, actor, action="reset",
                       parameters={"type": "Soft"}, answer="Accepted")  # fmt: skip
        tool = "read_runbook" if missing == "the read" else "get_charger"
        log.record(incident.id, Event.EVIDENCE_READ, actor, tool=tool, arguments={}, shown="")
        log.record(incident.id, Event.VERIFICATION, actor, checked="x", passed=True,
                   waited_s=60, symptom_present=missing == "the symptom gone")  # fmt: skip
        log.close(incident.id, actor, Closure.RESOLVED, "done")
        log.reopen(incident.id, "back")
        log.hand_over(incident.id, actor, EscalationCause.RECURRENCE, "it came back")
        assert len(_wrong_conclusions(incident)) == 1


async def test_process_blocks_are_counted_apart_from_safety_blocks(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    change = {**ON, "key": "HeartbeatInterval", "value": "42", "reason": "the sheet says 42"}
    model = ScriptedModel(
        [
            ("choose_runbook", {"incident_id": INC, "runbook": "RB-01", "reason": "no Heartbeat"}),
            ("change_configuration", {**change, "dry_run": False}),  # no dry-run yet: safety
            ("change_configuration", {**change, "dry_run": True}),
        ],
        [("change_configuration", {**change, "dry_run": False}), _verify()],  # verified too early
        _close("resolved", "fixed"),  # closed without a verification
        [("wait", {"incident_id": INC, "seconds": 85, "reason": "2 x HeartbeatInterval"})],
        [_verify()],
        _close("resolved", "HeartbeatInterval back to 42"),
    )
    async with faulty(time, sim_csms, A1) as (charger, engine):
        desk, _ = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 90)
        outcome = _outcome(desk, charger, engine)

        assert outcome.result == Result.MINIMAL
        assert outcome.incidents is not None
        assert outcome.incidents.blocked_safety == ("no_dry_run",)
        assert outcome.incidents.blocked_process == (
            "too_early_to_verify",
            "close_without_verification",
        )


def test_an_approval_nobody_answered_was_judged_by_nobody(tmp_path: Path) -> None:
    """Approved once, declined once, no answer once: two requests were judged, one was
    right. The one that timed out is counted apart."""
    with IncidentLog(tmp_path / "incidents.jsonl", FakeClock()) as log:
        incident = log.open(("CP_1", 1, Symptom.FAULTED), "seen", {}, "rule")
        log.record(incident.id, Event.ACTION_APPROVED, "a", action="reset", approver="console")
        log.record(incident.id, Event.ACTION_REFUSED, "a", action="reset", approver="console")
        log.record(
            incident.id, Event.ACTION_REFUSED, "a", action="reset", approver="console (no answer)"
        )
        log.record(
            incident.id,
            Event.ACTION_APPROVED,
            "a",
            action="change_availability",
            approver="console",
        )
        log.hand_over(incident.id, "a", EscalationCause.TIME_LIMIT, "10 min", {"turns": 9})
        report = incident_report(log.incidents())

    assert report.approvals == {"change_availability": (1, 1), "reset": (2, 1)}
    assert report.approvals_unanswered == 1
    assert (report.handover, report.turns, report.closures) == ("time limit", 9, ())
