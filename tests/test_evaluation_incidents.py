"""The evaluation reading the incident log: what a worked incident adds to a result (its
closure, blocked attempts, approvals, cost), a handover as its own outcome, and a wrong
conclusion scored as wrong."""

import json
from pathlib import Path
from typing import Any

from agent_helpers import Desk, work_incident
from fake_model import ScriptedModel, Step, error
from fakes import CsmsHarness
from fault_helpers import DEFAULT_SHEET, INJECT_AT, faulty
from ocpp_ops.agent.incidents import (
    Closure,
    EscalationCause,
    Event,
    IncidentLog,
    Symptom,
    read_incident_log,
)
from ocpp_ops.agent.loop import Limits
from ocpp_ops.agent.model import Stop
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.evaluate import (
    Outcome,
    Result,
    _last_word,
    evaluate,
    incident_report,
    model_errors,
)
from ocpp_ops.faults.ground_truth import ground_truth
from ocpp_ops.faults.scenario import FaultEntry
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
        assert model_errors(incident.events) == 0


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


def test_resolved_is_the_last_word_until_the_incident_is_handed_over(tmp_path: Path) -> None:
    """A "resolved" that the detector alone reopened is still what was concluded (wrongly,
    if the problem is there). Reopened and then handed over, the conclusion was withdrawn:
    it is a handover, not a wrong conclusion on top of it."""
    with IncidentLog(tmp_path / "incidents.jsonl", FakeClock()) as log:
        incident = log.open(("CP_1", None, Symptom.HEARTBEAT), "late", {}, "a rule")
        assert _last_word(incident) is None
        log.close(incident.id, "script", Closure.RESOLVED, "restored")
        assert _last_word(incident) == Closure.RESOLVED
        log.reopen(incident.id, "late again")
        assert _last_word(incident) == Closure.RESOLVED  # nobody said otherwise
        log.hand_over(incident.id, "script", EscalationCause.RECURRENCE, "it came back")
        assert _last_word(incident) is None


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
