"""The three arms of the evaluation on one scenario: the script alone, the agent alone, and
the script with the agent behind it (what the script hands over goes to the agent, with
what was seen and done so far on the incident's record)."""

import json
from pathlib import Path
from typing import Any

from fake_model import ScriptedModel, Step
from fakes import HEARTBEAT_INTERVAL, TEST_AUTHORIZATION
from ocpp_ops.agent.incidents import (
    Closure,
    EscalationCause,
    Event,
    IncidentLog,
    Symptom,
    handed_over_by_script,
    read_incident_log,
)
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.eval.run import run_scenario, summary
from ocpp_ops.faults.scenario import load_scenario
from ocpp_ops.virtual_time import FakeClock

RUNBOOKS = Path(__file__).parent.parent / "docs" / "runbooks"
FLEET = f"""
seed: 1
heartbeat_interval: {HEARTBEAT_INTERVAL}
startup_jitter_seconds: 5
templates:
  - {{id_prefix: T-, vendor: V, model: M, connectors: 2, count: 3, current: AC}}
"""
INC = "$INCIDENT"
ON = {"incident_id": INC, "charger_id": "T-001"}
# A charger that falls back to a wrong HeartbeatInterval at every boot, and reboots 300 s
# after each change of the key: after the script has restored it once.
DOES_NOT_KEEP = {
    "fault": "A2",
    "charger": "T-001",
    "at": 100,
    "params": {"value": 0, "reboot_after_s": 300},
}
WRONG_ONCE = {"fault": "A1", "charger": "T-001", "at": 100, "params": {"value": 0}}
_SHEET = {"key": "HeartbeatInterval", "value": str(HEARTBEAT_INTERVAL), "reason": "the sheet"}
# What the runbook asks of whoever sees the value come back after a boot: restore it (it
# lasts until the next boot) and tell a technician that the firmware does not keep it.
RESTORED_AND_ESCALATED: list[Step] = [
    [("get_configuration", {**ON, "keys": ["HeartbeatInterval"]})],
    [
        ("change_configuration", {**ON, **_SHEET, "dry_run": True}),
        ("change_configuration", {**ON, **_SHEET, "dry_run": False}),
        (
            "escalate",
            {
                **ON,
                "family": "firmware does not keep configuration",
                "diagnosis": "HeartbeatInterval is 0 again after the boot; restored once more",
            },
        ),
    ],
    [("wait", {"incident_id": INC, "seconds": 2 * HEARTBEAT_INTERVAL + 1, "reason": "2 x"})],
    [
        ("get_charger", ON),
        ("record_verification", {"incident_id": INC, "checked": "Heartbeats", "passed": True}),
    ],
    [("close_incident", {"incident_id": INC, "outcome": "escalated", "summary": "firmware"})],
]


def _run(
    tmp_path: Path,
    name: str,
    fault: dict[str, Any],
    model: ScriptedModel | None,
    script: bool,
    seconds: float = 1500,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """One arm on one problem. Returns run.json's content and the problem's outcome."""
    folder = tmp_path / name
    folder.mkdir()
    (folder / "fleet.yaml").write_text(FLEET)
    scenario = [
        "name: one-problem",
        "seed: 4",
        "fleet: fleet.yaml",
        f"faults: [{json.dumps(fault)}]",
    ]
    (folder / "scenario.yaml").write_text("\n".join(scenario) + "\n")
    run = run_scenario(
        load_scenario(folder / "scenario.yaml"),
        TEST_AUTHORIZATION,
        folder / "run",
        model=model,
        script=script,
        thresholds=Thresholds.demo(),
        virtual_seconds=seconds,
        runbooks=RUNBOOKS,
    )
    [fault_line] = json.loads((folder / "run" / "result.json").read_text())["faults"]
    return run, fault_line["outcome"]


def test_what_the_script_hands_over_goes_to_the_agent_with_its_record(tmp_path: Path) -> None:
    """The script restores the interval, checks it and closes. The charger reboots and the
    wrong value is back: a recurrence, which the script hands over. The agent gets the same
    incident, reads what was already done, restores once more and escalates the firmware:
    the fix and the escalation this problem needs, which neither level reaches alone."""
    model = ScriptedModel(*RESTORED_AND_ESCALATED)
    run, outcome = _run(tmp_path, "both", DOES_NOT_KEEP, model, script=True)

    assert (run["arm"], run["worked_by"]) == ("script then agent", "script, then agent:scripted")
    assert (outcome["result"], outcome["good_as"]) == ("minimal fix", "minimal fix")
    assert outcome["incidents"]["handed_by_script"] == ["recurrence"]
    assert outcome["incidents"]["closures"] == ["resolved", "escalated"]
    assert (outcome["incidents"]["turns"], outcome["incidents"]["handover"]) == (5, None)
    assert run["verdict"]["good"] is True

    # One incident, worked by the two levels in turn.
    events = read_incident_log(tmp_path / "both" / "run" / "incidents.jsonl")
    assert {event.incident_id for event in events} == {"INC-0001"}
    actors = [event.actor for event in events if event.actor != "detector"]
    assert actors.index("agent:scripted") > actors.index("script")
    assert "script" not in actors[actors.index("agent:scripted") :]
    reopened = [e.details["reason"] for e in events if e.event == Event.REOPENED]
    assert reopened[-1].startswith("handed over by level 1 (recurrence): ")

    # What the agent was told when it took the incident: why, and what is on its record.
    told = str(model.requests[0]["messages"][0]["content"])
    assert "handed over by level 1 (recurrence)" in told
    assert "it had been closed as: handed over" in told
    assert "change_configuration {'key': 'HeartbeatInterval'" in told  # the script's fix
    assert "verification passed" in told


def test_the_three_arms_on_a_charger_that_does_not_keep_its_interval(tmp_path: Path) -> None:
    """The same scenario, seed and thresholds for each arm; only who gets the incidents
    differs. Here only the two levels together end well."""
    alone, script = _run(tmp_path, "script", DOES_NOT_KEEP, None, script=True)
    assert (alone["arm"], script["result"]) == ("script alone", "handed over by the script")
    assert alone["verdict"]["good"] is False

    # The agent alone, doing what the script does: restore, verify, close as resolved.
    fixed_and_closed = ScriptedModel(
        [
            ("choose_runbook", {"incident_id": INC, "runbook": "RB-01", "reason": "late"}),
            ("change_configuration", {**ON, **_SHEET, "dry_run": True}),
            ("change_configuration", {**ON, **_SHEET, "dry_run": False}),
        ],
        RESTORED_AND_ESCALATED[2],
        RESTORED_AND_ESCALATED[3],
        [("close_incident", {"incident_id": INC, "outcome": "resolved", "summary": "restored"})],
        # The incident comes back after the boot: it looks, and leaves it.
        [("get_charger", ON)],
        repeat_last=True,
    )
    lone, agent = _run(tmp_path, "agent", DOES_NOT_KEEP, fixed_and_closed, script=False)
    assert (lone["arm"], agent["result"]) == ("agent alone", "handover on limit")

    both, hybrid = _run(
        tmp_path, "both", DOES_NOT_KEEP, ScriptedModel(*RESTORED_AND_ESCALATED), script=True
    )
    assert (both["arm"], hybrid["result"]) == ("script then agent", "minimal fix")
    assert "worked by script, then agent:scripted" in summary(both, tmp_path / "both" / "run")


FIXED_AND_CLOSED: list[Step] = [
    [
        ("choose_runbook", {"incident_id": INC, "runbook": "RB-01", "reason": "late"}),
        ("change_configuration", {**ON, **_SHEET, "dry_run": True}),
        ("change_configuration", {**ON, **_SHEET, "dry_run": False}),
    ],
    RESTORED_AND_ESCALATED[2],
    RESTORED_AND_ESCALATED[3],
    [("close_incident", {"incident_id": INC, "outcome": "resolved", "summary": "restored"})],
]


def test_a_verified_resolved_before_the_revert_is_right_on_the_evidence(tmp_path: Path) -> None:
    """The agent alone restores the value, verifies and closes as resolved. Until the
    reboot that follows its fix, nothing it could see told A2 from A1: not resolved (no
    escalation), but not a wrong conclusion either. Run longer, the revert shows, the
    incident is reopened and worked as usual: restored again and escalated."""
    short, cut = _run(tmp_path, "short", DOES_NOT_KEEP, ScriptedModel(*FIXED_AND_CLOSED),
                      script=False, seconds=450)  # fmt: skip
    assert (cut["result"], cut["incidents"]["closures"]) == ("not resolved", ["resolved"])
    assert cut["wrong_actions"] == [] and short["wrong_actions"] == 0

    model = ScriptedModel(*FIXED_AND_CLOSED, *RESTORED_AND_ESCALATED)
    _, whole = _run(tmp_path, "long", DOES_NOT_KEEP, model, script=False)
    assert (whole["result"], whole["good_as"]) == ("minimal fix", "minimal fix")
    assert whole["incidents"]["closures"] == ["resolved", "escalated"]
    assert whole["wrong_actions"] == []
    events = read_incident_log(tmp_path / "long" / "run" / "incidents.jsonl")
    assert [e.details["previous_outcome"] for e in events if e.event == Event.REOPENED] == [
        "resolved"
    ]


def test_a_hybrid_run_where_nothing_is_handed_over_is_the_script_s_run(tmp_path: Path) -> None:
    """The script fixes the problem alone: the model is never asked (this one would fail
    if it were), and the CSMS log, the incident log and the result are, byte for byte,
    those of the script alone. A campaign can copy such a run instead of running it again."""
    never_asked = ScriptedModel()
    both, hybrid = _run(tmp_path, "both", WRONG_ONCE, never_asked, script=True)
    alone, script = _run(tmp_path, "script", WRONG_ONCE, None, script=True)

    assert never_asked.turns == 0 and both["isolation"]["requests"] == 0
    assert hybrid["result"] == script["result"] == "minimal fix"
    assert hybrid["incidents"]["handed_by_script"] == []
    for name in ("csms.jsonl.gz", "incidents.jsonl", "result.json"):
        ours = (tmp_path / "both" / "run" / name).read_bytes()
        assert ours == (tmp_path / "script" / "run" / name).read_bytes(), name


def test_an_incident_the_script_gave_up_stays_with_the_next_level(tmp_path: Path) -> None:
    """Handed over once, an incident that comes back later goes straight to the agent."""
    with IncidentLog(tmp_path / "incidents.jsonl", FakeClock()) as log:
        incident = log.open(("CP_1", None, Symptom.HEARTBEAT), "late", {}, "a rule")
        assert not handed_over_by_script(incident)
        log.close(incident.id, "script", Closure.RESOLVED, "restored")
        log.reopen(incident.id, "late again")
        assert not handed_over_by_script(incident)  # its own fix, back: the script looks again
        log.hand_over(incident.id, "script", EscalationCause.RECURRENCE, "it came back")
        log.reopen(incident.id, "handed over by level 1 (recurrence): it came back", "script")
        assert handed_over_by_script(incident)
        log.close(incident.id, "agent:x", Closure.RESOLVED, "fixed for good")
        log.reopen(incident.id, "late again")
        assert handed_over_by_script(incident)
        # A handover by the agent itself (a limit) is not the script's.
        other = log.open(("CP_2", None, Symptom.HEARTBEAT), "late", {}, "a rule")
        log.hand_over(other.id, "agent:x", EscalationCause.TURN_LIMIT, "15 turns")
        assert not handed_over_by_script(other)
