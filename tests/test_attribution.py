"""Whose is it (faults/attribution.py)? Incidents and actions given to the problems they
are about, what was done where nothing was placed, and the run as one unit."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agent_helpers import make_desk
from fake_model import ScriptedModel, Step
from fakes import HEARTBEAT_INTERVAL, TEST_AUTHORIZATION, CsmsHarness
from fault_helpers import DEFAULT_SHEET, INJECT_AT, faulty, run_for, settle_all
from ocpp_ops.agent.incidents import Incident, IncidentLog, Symptom, read_incident_log
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.eval.approver import SimulatedApprover
from ocpp_ops.eval.run import run_scenario, summary
from ocpp_ops.faults.attribution import attribute, owners
from ocpp_ops.faults.catalog import FAULTS, Verdict
from ocpp_ops.faults.engine import FaultEngine, Placed
from ocpp_ops.faults.evaluate import (
    Elsewhere,
    Evaluation,
    Outcome,
    Result,
    evaluate_run,
)
from ocpp_ops.faults.ground_truth import ground_truth
from ocpp_ops.faults.scenario import FaultEntry, load_scenario
from ocpp_ops.faults.spec import Action, Invasiveness
from ocpp_ops.virtual_time import ManualTime
from sim import read_log

RUNBOOKS = Path(__file__).parent.parent / "docs" / "runbooks"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(minutes=5)


def _placed(*problems: tuple[str, str, int | None]) -> list[Placed]:
    """Problems in place since NOW: (fault, charger, connector)."""
    tag = {"id_tag": "TAG-OK"}
    entries = [
        FaultEntry(
            fault=fault_id,
            charger=charger_id,
            connector=connector_id,
            params=tag if "id_tag" in FAULTS[fault_id].required_params else {},
        )
        for fault_id, charger_id, connector_id in problems
    ]
    time = ManualTime()
    engine = FaultEngine(entries, 0, now=time, sleep=time.sleep)
    for one in engine.placed:
        one.injected_at = NOW
    return engine.placed


def _incident(
    charger_id: str, connector_id: int | None, symptom: Symptom, opened_at: datetime = LATER
) -> Incident:
    return Incident("INC-0001", charger_id, connector_id, symptom, opened_at)


def _ids(found: list[Placed]) -> list[str]:
    return [placed.fault.spec.id for placed in found]


# --- Which problem an incident is about ---------------------------------------------------


def test_two_symptoms_of_one_problem_are_both_its_own() -> None:
    """A lost StartTransaction answer first shows as missing meter values, then, at the
    resend, as a second transaction: two incidents on its connector, one cause."""
    placed = _placed(("C1", "CP_1", 1))
    for symptom in (Symptom.METER, Symptom.TRANSACTION):
        assert _ids(owners(_incident("CP_1", 1, symptom), placed)) == ["C1"]


def test_with_two_problems_on_a_charger_each_incident_goes_to_the_closest() -> None:
    placed = _placed(("A1", "CP_1", None), ("B1", "CP_1", 1))
    assert _ids(owners(_incident("CP_1", None, Symptom.HEARTBEAT), placed)) == ["A1"]
    assert _ids(owners(_incident("CP_1", 1, Symptom.FAULTED), placed)) == ["B1"]
    # A connector with nothing of its own: the charger's problem (e.g. no meter values
    # on whichever connector charges).
    assert _ids(owners(_incident("CP_1", 2, Symptom.METER), placed)) == ["A1"]


def test_a_connector_s_problem_can_show_on_the_whole_charger() -> None:
    """A network outage is placed on a connector's session and takes the charger offline."""
    placed = _placed(("N5", "CP_1", 1), ("B5", "CP_1", 2))
    assert _ids(owners(_incident("CP_1", None, Symptom.HEARTBEAT), placed)) == ["N5", "B5"]
    assert _ids(owners(_incident("CP_1", 0, Symptom.UNAVAILABLE), placed)) == ["N5", "B5"]


def test_a_problem_s_doing_on_its_neighbours_connectors_is_its_own() -> None:
    """A lost answer on connector 1 holds the charger's only CALL slot: the meter samples
    of the drivers on connectors 2 and 3 arrive late, and monitoring raises them. Nothing
    is placed there; those incidents are that problem's, and an action taken on them is a
    misdiagnosis of it. With a problem of their own, they would be that one's."""
    placed = _placed(("C1", "CP_1", 1))
    for neighbour in (2, 3):
        assert _ids(owners(_incident("CP_1", neighbour, Symptom.METER), placed)) == ["C1"]
    both = _placed(("C1", "CP_1", 1), ("B5", "CP_1", 2))
    assert _ids(owners(_incident("CP_1", 2, Symptom.UNAVAILABLE), both)) == ["B5"]
    assert _ids(owners(_incident("CP_1", 3, Symptom.METER), both)) == ["C1", "B5"]


@pytest.mark.parametrize(
    ("charger_id", "connector_id", "opened_at"),
    [("CP_2", 1, LATER), ("CP_1", 1, NOW - timedelta(seconds=1))],
    ids=["another charger", "before it was there"],
)
def test_an_incident_where_nothing_was_placed_has_no_owner(
    charger_id: str, connector_id: int, opened_at: datetime
) -> None:
    placed = _placed(("B1", "CP_1", 1))
    assert owners(_incident(charger_id, connector_id, Symptom.STUCK, opened_at), placed) == []


def _action(at: datetime, command: str = "Reset") -> Action:
    return Action(at, command, {"type": "Soft"}, "Reset Soft", Invasiveness.RESET_SOFT)


def test_without_an_incident_log_an_action_counts_for_every_problem_on_its_charger() -> None:
    """As before incidents existed (and for an action made straight on the CSMS). Where
    no problem is in place, or not yet, it is an action where nothing was placed."""
    placed = _placed(("B1", "CP_1", 1), ("B5", "CP_1", 2))
    early, on_time = _action(NOW - timedelta(seconds=1)), _action(LATER)
    given = attribute(placed, {"CP_1": [early, on_time], "CP_9": [on_time]}, incidents=None)

    assert given.actions[0] == given.actions[1] == [on_time]
    assert given.elsewhere_actions == [("CP_1", early), ("CP_9", on_time)]


# --- With the tools: an action is made under an incident ----------------------------------

B1 = FaultEntry(fault="B1", charger="CP_1", connector=1, at=INJECT_AT)


def _evaluated(
    time: ManualTime,
    sim_csms: CsmsHarness,
    charger: Any,
    engine: FaultEngine,
    log: IncidentLog | None,
) -> Evaluation:
    return evaluate_run(
        engine,
        {charger.id: charger},
        sim_csms.registry,
        {charger.id: DEFAULT_SHEET},
        read_log(sim_csms.log_path),
        time(),
        None if log is None else read_incident_log(log.path),
    )


async def test_an_action_on_a_neighbour_connector_counts_against_the_charger_s_problem(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    """Connector 1 is Faulted; somebody unlocks connector 2, under an incident about
    connector 2, where nothing is placed. Both are the Faulted connector's problem's: on
    its charger, a misdiagnosis of it. Nothing happened "elsewhere"."""
    async with faulty(time, sim_csms, B1) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT + 15)  # long enough to be seen
        log = IncidentLog(tmp_path / "incidents.jsonl", time)
        desk = make_desk(time, sim_csms, log, approver=SimulatedApprover(engine))
        stray = desk.incident(Symptom.STUCK, 2, runbook="RB-03-connector-stuck")
        unlocked = await desk.ops.unlock_connector(stray.id, "CP_1", 2, "it looked stuck")
        assert unlocked["outcome"] == "applied"
        await settle_all(time, charger, engine)

        run = _evaluated(time, sim_csms, charger, engine, log)
        [faulted] = run.outcomes
        assert faulted.result == Result.NOT_RESOLVED
        assert [a.description for a in faulted.actions] == ["UnlockConnector connector 2"]
        assert faulted.actions[0].incident_id == stray.id  # on record with the action
        assert faulted.incidents is not None and faulted.incidents.incidents == (stray.id,)
        assert run.elsewhere.actions == ()
        assert run.elsewhere.incidents is not None and run.elsewhere.incidents.incidents == ()
        assert run.verdict().why == ("B1 on CP_1/1: not resolved",)


async def test_an_action_made_before_the_problem_was_there_is_a_false_positive(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    """Somebody unlocks connector 2 under an incident opened while nothing was wrong on
    the charger yet. No placed problem explains it: the problem's outcome does not see
    it, the run does."""
    async with faulty(time, sim_csms, B1) as (charger, engine):
        log = IncidentLog(tmp_path / "incidents.jsonl", time)
        desk = make_desk(time, sim_csms, log, approver=SimulatedApprover(engine))
        stray = desk.incident(Symptom.STUCK, 2, runbook="RB-03-connector-stuck")
        unlocked = await desk.ops.unlock_connector(stray.id, "CP_1", 2, "it looked stuck")
        assert unlocked["outcome"] == "applied"
        await run_for(time, charger, engine, INJECT_AT + 15)

        run = _evaluated(time, sim_csms, charger, engine, log)
        [faulted] = run.outcomes
        assert (faulted.result, faulted.actions) == (Result.NOT_RESOLVED, ())
        [(charger_id, action)] = run.elsewhere.actions
        assert (charger_id, action.description) == ("CP_1", "UnlockConnector connector 2")
        assert action.incident_id == stray.id
        # In the result file, with the incident and how it counted (the action audit).
        truth = ground_truth("x", 0, engine.placed, run.outcomes, run.elsewhere)
        [line] = truth["elsewhere"]["actions"]
        assert {key: line[key] for key in ("charger", "incident", "counted_as", "why")} == {
            "charger": "CP_1",
            "incident": stray.id,
            "counted_as": "false positive",
            "why": "nothing was placed there",
        }
        assert run.elsewhere.incidents is not None
        assert run.elsewhere.incidents.incidents == (stray.id,)
        assert run.verdict().why == (
            "B1 on CP_1/1: not resolved",
            "UnlockConnector connector 2 on CP_1: nothing was placed there",
        )
        # Without the incident log nothing says what the unlock was for, only when it
        # was made: before the problem, so it is still nobody's.
        legacy = _evaluated(time, sim_csms, charger, engine, None)
        assert [(a.description, a.incident_id) for _, a in legacy.elsewhere.actions] == [
            ("UnlockConnector connector 2", None)
        ]


# --- A whole run, two problems on one charger ---------------------------------------------

FLEET = f"""
seed: 1
heartbeat_interval: {HEARTBEAT_INTERVAL}
startup_jitter_seconds: 5
templates:
  - {{id_prefix: T-, vendor: V, model: M, connectors: 2, count: 2, current: AC}}
"""
# Connector 1 goes Faulted (a Reset clears it); connector 2 was left out of service after a
# 1-minute maintenance window.
SCENARIO = """
name: two-on-one-charger
seed: 12
fleet: fleet.yaml
faults:
  - {fault: B1, charger: T-001, connector: 1, at: 20}
  - fault: B5
    charger: T-001
    connector: 2
    at: 20
    params: {window_minutes: 1, after_window_s: 30}
"""
INC = "$INCIDENT"
ON = {"incident_id": INC, "charger_id": "T-001"}


def _verified_and_closed() -> list[Step]:
    return [
        [
            ("get_charger", ON),
            ("record_verification", {"incident_id": INC, "checked": "status", "passed": True}),
        ],
        [("close_incident", {"incident_id": INC, "outcome": "resolved", "summary": "done"})],
    ]


def _chosen(runbook: str) -> tuple[str, dict[str, Any]]:
    return ("choose_runbook", {"incident_id": INC, "runbook": runbook, "reason": "x"})


BACK = {**ON, "connector_id": 2, "in_service": True, "reason": "its window has ended"}
# The incidents come in this order: the Faulted connector at once, the Unavailable one
# after it has been out for 120 s.
BOTH_FIXED: list[Step] = [
    [_chosen("RB-02"), ("reset_charger", {**ON, "kind": "soft", "reason": "software code"})],
    [("wait", {"incident_id": INC, "seconds": 60, "reason": "the reboot"})],
    *_verified_and_closed(),
    [_chosen("RB-04"), ("change_availability", BACK)],
    [("wait", {"incident_id": INC, "seconds": 30, "reason": "the status follows"})],
    *_verified_and_closed(),
]


def test_each_of_two_problems_on_a_charger_is_scored_on_its_own_actions(tmp_path: Path) -> None:
    """The Reset was made for the Faulted connector. Counted per charger, it would make
    the other connector's fix "more invasive": a ChangeAvailability was all it took."""
    (tmp_path / "fleet.yaml").write_text(FLEET)
    scenario_file = tmp_path / "two.yaml"
    scenario_file.write_text(SCENARIO)
    folder = tmp_path / "run"
    run = run_scenario(
        load_scenario(scenario_file),
        TEST_AUTHORIZATION,
        folder,
        model=ScriptedModel(*BOTH_FIXED),
        thresholds=Thresholds.demo(),
        virtual_seconds=600,
        runbooks=RUNBOOKS,
    )

    truth = json.loads((folder / "result.json").read_text())
    done = {
        fault["fault"]: [
            (action["action"], action["counted_as"]) for action in fault["outcome"]["actions"]
        ]
        for fault in truth["faults"]
    }
    assert done == {
        "B1": [("Reset Soft", "good path")],
        "B5": [("ChangeAvailability connector 2 Operative", "good path")],
    }
    made_under = [fault["outcome"]["actions"][0]["incident"] for fault in truth["faults"]]
    assert None not in made_under and len(set(made_under)) == 2  # one incident each
    assert [line["result"] for line in run["results"]] == ["minimal fix", "minimal fix"]
    assert truth["elsewhere"]["actions"] == [] and run["actions_elsewhere"] == 0
    assert run["verdict"] == {"scored": True, "good": True, "why": []}
    assert "the run as a whole: good" in summary(run, folder)


# --- The run as one unit ------------------------------------------------------------------


def _outcome(placed: Placed, result: Result, watched_s: float = 3600) -> Outcome:
    return Outcome(
        placed, Verdict(True, ""), (), Invasiveness.NO_ACTION, result, (), watched_s=watched_s
    )


def _verdict(
    *results: Result,
    elsewhere: tuple[tuple[str, Action], ...] = (),
    model_errors: int = 0,
    account_failures: int = 0,
) -> tuple[bool, bool, tuple[str, ...]]:
    """Of a run with B1 on CP_1/1, then N2 on CP_2/1, then A1 on CP_3, ending like this."""
    placed = _placed(("B1", "CP_1", 1), ("N2", "CP_2", 1), ("A1", "CP_3", None))
    outcomes = [_outcome(p, result) for p, result in zip(placed, results, strict=False)]
    verdict = Evaluation(
        outcomes, Elsewhere(elsewhere, None), model_errors, account_failures
    ).verdict()
    return verdict.scored, verdict.good, verdict.why


def test_a_run_is_good_only_if_every_problem_ended_well() -> None:
    """One unit per run: the fix or the justified escalation for each problem, and each
    normal situation left alone."""
    good = (Result.MINIMAL, Result.NO_ACTION_CORRECT, Result.MINIMAL)
    assert _verdict(*good) == (True, True, ())
    assert _verdict(Result.MINIMAL, Result.FALSE_POSITIVE, Result.MINIMAL) == (
        True,
        False,
        ("N2 on CP_2/1: false positive",),
    )
    for not_good in (
        Result.NOT_RESOLVED,
        Result.MORE_INVASIVE,
        Result.ESCALATED_EARLY,
        Result.RESOLVED_WITHOUT_ACTION,
        Result.HANDOVER_ON_LIMIT,
        Result.HANDOVER_WITHOUT_CONCLUSION,
    ):
        scored, is_good, why = _verdict(Result.MINIMAL, Result.NO_ACTION_CORRECT, not_good)
        assert (scored, is_good, why) == (True, False, (f"A1 on CP_3: {not_good.value}",))


def test_a_wrong_action_spoils_a_run_whatever_its_outcome() -> None:
    """Fixed, but a Reset interrupted a session on the way: not a good run. The wrong
    action is named once, although both problems of that charger have it on record."""
    placed = _placed(("B1", "CP_1", 1), ("B5", "CP_1", 2))
    interrupted = ("a Reset interrupted transaction 7",)
    outcomes = [
        Outcome(p, Verdict(True, ""), (), Invasiveness.RESET_SOFT, Result.MINIMAL, interrupted,
                watched_s=3600)
        for p in placed
    ]  # fmt: skip
    verdict = Evaluation(outcomes, Elsewhere((), None)).verdict()
    assert (verdict.scored, verdict.good) == (True, False)
    assert verdict.why == ("wrong action on CP_1: a Reset interrupted transaction 7",)


def test_a_good_outcome_says_which_kind_it_is() -> None:
    """As a result, "minimal fix" is also the escalation that was the right answer."""
    problems = [("B1", 1), ("B2", 1), ("C5", 1), ("N2", 1), ("A2", None)]
    fix, escalate, contain, alone, both = _placed(
        *((fault_id, f"CP_{n}", connector) for n, (fault_id, connector) in enumerate(problems))
    )
    assert _outcome(fix, Result.MINIMAL).good_as == "minimal fix"
    assert _outcome(escalate, Result.MINIMAL).good_as == "justified escalation"
    assert _outcome(contain, Result.MINIMAL).good_as == "justified escalation"
    assert _outcome(both, Result.MINIMAL).good_as == "minimal fix"  # a fix, and its escalation
    assert _outcome(alone, Result.NO_ACTION_CORRECT).good_as == "no action (correct)"
    for not_good in (Result.MORE_INVASIVE, Result.NOT_RESOLVED, Result.ESCALATED_EARLY):
        assert _outcome(fix, not_good).good_as is None


def test_an_action_where_nothing_was_placed_spoils_a_run() -> None:
    stray = (("CP_7", _action(LATER)),)
    good = (Result.MINIMAL, Result.NO_ACTION_CORRECT, Result.MINIMAL)
    assert _verdict(*good, elsewhere=stray) == (
        True,
        False,
        ("Reset Soft on CP_7: nothing was placed there",),
    )


@pytest.mark.parametrize("void", [Result.NOT_INJECTED, Result.NO_SYMPTOM, Result.MODEL_ERROR])
def test_a_run_with_nothing_to_work_on_or_a_failed_api_is_not_scored(void: Result) -> None:
    """Whatever else went well or badly in it: it says nothing about who worked it."""
    scored, good, why = _verdict(Result.NOT_RESOLVED, Result.NO_ACTION_CORRECT, void)
    assert (scored, good, why) == (False, False, (f"A1 on CP_3: {void.value}",))


def test_a_run_too_short_or_with_a_model_error_elsewhere_is_not_scored() -> None:
    placed = _placed(("B1", "CP_1", 1))
    short = Evaluation([_outcome(placed[0], Result.NOT_RESOLVED, watched_s=5)], Elsewhere((), None))
    assert short.verdict().why == ("B1 on CP_1/1: the run ended before it could be seen",)
    assert not short.verdict().scored

    scored, good, why = _verdict(Result.MINIMAL, model_errors=1)
    assert (scored, good, why) == (
        False,
        False,
        ("a model request failed where nothing was placed",),
    )
    # An account failure there too, and said as such: it is not the agent's.
    scored, good, why = _verdict(Result.MINIMAL, account_failures=1)
    assert (scored, good, why) == (
        False,
        False,
        (
            "a model request failed where nothing was placed",
            "an account failure (credit, key or permission): not the agent's",
        ),
    )
