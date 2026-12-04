"""The agent from the fleet CLI: its flags, the API key rule, the console's lines, and one
real run of a scenario with a scripted model (no key, no network)."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from fake_model import ScriptedModel
from ground_truth_guard import ground_truth_in, ground_truth_in_jsonl
from ocpp_ops.agent.console import describe
from ocpp_ops.agent.incidents import Event, IncidentEvent, read_incident_log
from ocpp_ops.fleet.__main__ import main, parse_args

ROOT = Path(__file__).parent.parent
FLEET = """
seed: 1
heartbeat_interval: 30
startup_jitter_seconds: 0
templates:
  - {id_prefix: A-, vendor: V, model: M, connectors: 2, count: 2, current: AC}
"""
SCENARIO = """
name: agent-cli
seed: 5
fleet: fleet.yaml
usage: false
chargers: [A-001]
faults:
  - {fault: B1, charger: A-001, connector: 1, at: 1}
"""
INC = "$INCIDENT"
ON = {"incident_id": INC, "charger_id": "A-001"}


def _files(tmp_path: Path) -> list[str]:
    (tmp_path / "fleet.yaml").write_text(FLEET)
    (tmp_path / "scenario.yaml").write_text(SCENARIO)
    return [
        "--scenario", str(tmp_path / "scenario.yaml"),
        "--port", "0",
        "--id-tags", str(ROOT / "id_tags.yaml"),
        "--runbooks", str(ROOT / "docs" / "runbooks"),
        "--log-dir", str(tmp_path / "logs"),
        "--ground-truth-dir", str(tmp_path / "truth"),
    ]  # fmt: skip


# --- Flags and the API key ----------------------------------------------------------------


def test_the_agent_flags_and_their_defaults() -> None:
    off = parse_args([])
    assert (off.agent, off.model, off.approver, off.thresholds) == (
        False,
        "claude-haiku-5-5",
        "console",
        "rb00",
    )
    on = parse_args(
        [
            "--agent",
            "--model",
            "claude-sonnet-5-5",
            "--approver",
            "simulated",
            "--thresholds",
            "demo",
        ]
    )
    assert (on.agent, on.model, on.approver, on.thresholds) == (
        True,
        "claude-sonnet-5-5",
        "simulated",
        "demo",
    )
    with pytest.raises(SystemExit):
        parse_args(["--agent", "--model", "claude-opus-5-5"])  # not one of the two


def test_a_real_model_needs_our_own_key_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked for before anything starts, and only for a real model. ANTHROPIC_API_KEY is
    not looked at: it does not help, and nothing here reads it."""
    monkeypatch.delenv("OCPP_OPS_ANTHROPIC_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-ours")
    with pytest.raises(SystemExit) as stopped:
        main([*_files(tmp_path), "--agent", "--approver", "simulated"])
    message = str(stopped.value)
    assert message.startswith("--agent: a real model needs an Anthropic API key")
    assert "OCPP_OPS_ANTHROPIC_KEY" in message and "ANTHROPIC_API_KEY is not read" in message
    assert not (tmp_path / "logs").exists()  # nothing was started


def test_no_key_is_looked_for_without_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OCPP_OPS_ANTHROPIC_KEY", raising=False)
    with pytest.raises(SystemExit, match="Invalid fleet file"):  # it got as far as the fleet
        main(["--fleet", "/no/such/fleet.yaml"])


def test_the_agent_needs_the_embedded_csms_and_the_simulated_approver_a_scenario(
    tmp_path: Path,
) -> None:
    model = ScriptedModel()
    with pytest.raises(SystemExit, match="--agent needs the embedded CSMS"):
        main(["--agent", "--csms-url", "ws://localhost:1"], model=model)
    with pytest.raises(SystemExit, match="--approver simulated needs a --scenario"):
        main(["--agent", "--approver", "simulated"], model=model)


# --- The console's lines ------------------------------------------------------------------


def _event(event: Event, connector_id: int | None = 1, **details: Any) -> IncidentEvent:
    return IncidentEvent(
        at=datetime(2026, 12, 1, 12, 1, 30, tzinfo=UTC),
        incident_id="INC-0003",
        seq=1,
        event=event,
        actor="agent:test",
        charger_id="CP_1",
        connector_id=connector_id,
        details=details,
    )


def test_one_line_per_incident_event() -> None:
    lines = [
        describe(
            _event(Event.OPENED, symptom="connector faulted", detail="connector 1 Faulted (X)",
                   evidence={}, threshold="any Faulted status")
        ),
        describe(_event(Event.RUNBOOK_CHOSEN, runbook="RB-02-connector-faulted", reason="Faulted")),
        describe(
            _event(Event.EVIDENCE_READ, tool="get_messages", arguments={},
                   shown="9 messages, 9 shown")
        ),
        describe(
            _event(Event.ACTION_PROPOSED, action="reset", parameters={"type": "Soft"},
                   reason="first time", dry_run=False, needs_approval=True)
        ),
        describe(_event(Event.ACTION_APPROVED, action="reset", approver="console")),
        describe(
            _event(Event.ACTION_BLOCKED, action="reset", rule="r",
                   reason="Transaction 3 is active.")
        ),
        describe(
            _event(Event.ACTION_APPLIED, action="reset", parameters={"type": "Soft"},
                   answer="Accepted")
        ),
        describe(
            _event(
                Event.VERIFICATION,
                checked="Available",
                passed=True,
                waited_s=60,
                symptom_present=False,
            )
        ),
        describe(
            _event(Event.CLOSED, None, outcome="resolved", summary="Available again",
                   check_again_at=None, usage={"turns": 5, "cost_usd": 0.0123})
        ),
    ]  # fmt: skip
    assert lines == [
        "12:01:30 INC-0003 CP_1/1 opened: connector faulted (connector 1 Faulted (X))",
        "12:01:30 INC-0003 CP_1/1 runbook_chosen: RB-02-connector-faulted",
        "12:01:30 INC-0003 CP_1/1 evidence_read: get_messages 9 messages, 9 shown",
        "12:01:30 INC-0003 CP_1/1 action_proposed: reset {'type': 'Soft'} (first time)",
        "12:01:30 INC-0003 CP_1/1 action_approved: reset, by console",
        "12:01:30 INC-0003 CP_1/1 action_blocked: reset: Transaction 3 is active.",
        "12:01:30 INC-0003 CP_1/1 action_applied: reset {'type': 'Soft'} -> Accepted",
        "12:01:30 INC-0003 CP_1/1 verification: passed after 60 s (Available)",
        "12:01:30 INC-0003 CP_1 closed: resolved: Available again [5 turns, $0.0123]",
    ]


# --- A real run of a scenario, with a scripted model --------------------------------------


@pytest.mark.slow
@pytest.mark.timeout(90)  # real time: 20 s of run, plus start and stop
def test_a_scenario_run_with_the_agent_from_the_command_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Embedded CSMS, one charger, a connector that goes Faulted with a software code: the
    detector opens the incident, the scripted agent resets with the simulated approver's
    yes, verifies, closes. The result file carries the evaluation and the incident's part."""
    model = ScriptedModel(
        [
            ("choose_runbook", {"incident_id": INC, "runbook": "RB-02", "reason": "Faulted"}),
            ("reset_charger", {**ON, "kind": "soft", "reason": "software code, first time"}),
        ],
        [("wait", {"incident_id": INC, "seconds": 8, "reason": "the reboot"})],
        [
            ("get_charger", ON),
            ("record_verification", {"incident_id": INC, "checked": "Available", "passed": True}),
        ],
        [("close_incident", {"incident_id": INC, "outcome": "resolved", "summary": "reset"})],
    )
    main(
        [*_files(tmp_path), "--agent", "--approver", "simulated", "--thresholds", "demo",
         "--duration", "20"],
        model=model,
    )  # fmt: skip

    [result_file] = (tmp_path / "truth").glob("agent-cli-*.json")
    [fault] = json.loads(result_file.read_text())["faults"]
    outcome = fault["outcome"]
    assert (outcome["result"], outcome["wrong_actions"]) == ("minimal fix", [])
    worked = outcome["incidents"]
    assert (worked["closures"], worked["handover"]) == (["resolved"], None)
    assert worked["approvals"] == {"reset": [1, 1]} and worked["turns"] == 4

    [incident_log] = (tmp_path / "logs").glob("incidents-*.jsonl")
    events = read_incident_log(incident_log)
    assert [e.event.value for e in events] == [
        "opened", "runbook_chosen", "action_proposed", "action_approved", "action_applied",
        "evidence_read", "evidence_read", "verification", "closed",
    ]  # fmt: skip
    assert {e.actor for e in events[1:]} == {"agent:scripted"}

    # The model's transcript, next to the incident log: one line for the run, one per turn.
    [transcript] = (tmp_path / "logs").glob("transcript-*.jsonl")
    lines = [json.loads(line) for line in transcript.read_text().splitlines()]
    assert [line["kind"] for line in lines] == ["run", "request", "request", "request", "request"]
    assert ground_truth_in_jsonl(transcript.read_text()) == []
    assert "agent-cli" not in transcript.read_text()

    printed = capsys.readouterr().out
    assert (
        "INC-0001 A-001/1 opened: connector faulted (connector 1 Faulted (ConnectorLockFailure))"
        in printed
    )
    assert "INC-0001 A-001/1 action_applied: reset {'type': 'Soft'} -> Accepted" in printed
    # What the agent was sent, and what the terminal showed: nothing of the scenario.
    assert ground_truth_in(model.everything_it_was_sent()) == []
    assert "agent-cli" not in model.everything_it_was_sent()
