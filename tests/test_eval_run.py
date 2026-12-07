"""One run of a scenario on virtual time and the folder it leaves (eval/run.py)."""

import gzip
import json
from pathlib import Path
from typing import Any

import pytest

from fake_model import ScriptedModel, Step, error
from fakes import DEFAULT_ID_TAGS, HEARTBEAT_INTERVAL, TEST_AUTHORIZATION
from ocpp_ops.agent.anthropic_model import KEY_VARIABLE
from ocpp_ops.agent.incidents import Event, read_incident_log
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.eval.run import CAMPAIGN_MAX_RETRIES, claude, main, run_scenario, summary
from ocpp_ops.faults.scenario import load_scenario

RUNBOOKS = Path(__file__).parent.parent / "docs" / "runbooks"
INC = "$INCIDENT"
ON = {"incident_id": INC, "charger_id": "T-001"}
FLEET = f"""
seed: 1
heartbeat_interval: {HEARTBEAT_INTERVAL}
startup_jitter_seconds: 5
templates:
  - {{id_prefix: T-, vendor: V, model: M, connectors: 2, count: 3, current: AC}}
"""
SCENARIO = """
name: one-wrong-interval
seed: 11
fleet: fleet.yaml
faults:
  - {fault: A1, charger: T-001, at: 20, params: {value: 0}}
"""
_SHEET = {"key": "HeartbeatInterval", "value": str(HEARTBEAT_INTERVAL), "reason": "the sheet"}
# The wrong interval, fixed and verified in five turns.
FIXED: list[Step] = [
    [("get_configuration", {**ON, "keys": ["HeartbeatInterval"]})],
    [
        ("choose_runbook", {"incident_id": INC, "runbook": "RB-01", "reason": "no Heartbeat"}),
        ("change_configuration", {**ON, **_SHEET, "dry_run": True}),
        ("change_configuration", {**ON, **_SHEET, "dry_run": False}),
    ],
    [("wait", {"incident_id": INC, "seconds": 2 * HEARTBEAT_INTERVAL + 1, "reason": "2 x"})],
    [
        ("get_charger", ON),
        ("record_verification", {"incident_id": INC, "checked": "Heartbeats", "passed": True}),
    ],
    [("close_incident", {"incident_id": INC, "outcome": "resolved", "summary": "fixed"})],
]


@pytest.fixture
def scenario_file(tmp_path: Path) -> Path:
    (tmp_path / "fleet.yaml").write_text(FLEET)
    path = tmp_path / "one-wrong-interval.yaml"
    path.write_text(SCENARIO)
    return path


def _run(scenario_file: Path, folder: Path, model: ScriptedModel | None) -> dict[str, Any]:
    """Ten minutes of virtual time, with the thresholds for runs of minutes."""
    return run_scenario(
        load_scenario(scenario_file),
        TEST_AUTHORIZATION,
        folder,
        model=model,
        thresholds=Thresholds.demo(),
        virtual_seconds=600,
        runbooks=RUNBOOKS,
        scenario_file=scenario_file,
    )


def _files(folder: Path) -> set[str]:
    return {path.name for path in folder.iterdir()}


def test_a_run_from_the_command_line_leaves_its_whole_folder(
    scenario_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "run"
    arguments = ["--scenario", scenario_file, "--out", folder, "--id-tags", DEFAULT_ID_TAGS]
    arguments += ["--thresholds", "demo", "--virtual-seconds", "600", "--runbooks", RUNBOOKS]
    main([str(argument) for argument in arguments], model=ScriptedModel(*FIXED))

    said = capsys.readouterr().out
    assert "one-wrong-interval: 3 chargers, 0.166667 h of virtual time" in said
    assert "worked by agent:scripted" in said and "A1 on T-001: minimal fix" in said
    assert "1 opened, 0 still open" in said and "MODEL ERROR" not in said
    assert "the run as a whole: good" in said and "FALSE POSITIVES" not in said
    assert _files(folder) == {
        "scenario.yaml",
        "csms.jsonl.gz",
        "incidents.jsonl",
        "transcript.jsonl.gz",  # compressed, and the plain file is gone
        "result.json",
        "run.json",
    }
    assert (folder / "scenario.yaml").read_text() == SCENARIO

    [fault] = json.loads((folder / "result.json").read_text())["faults"]
    assert (fault["fault"], fault["outcome"]["result"]) == ("A1", "minimal fix")
    assert fault["outcome"]["incidents"]["turns"] == 5
    # The action audit: the fix, with the incident it was made under and how it counted.
    [incident_id] = {event.incident_id for event in read_incident_log(folder / "incidents.jsonl")}
    [fixed] = fault["outcome"]["actions"]
    assert fixed["action"] == f"ChangeConfiguration HeartbeatInterval={HEARTBEAT_INTERVAL}"
    assert (fixed["incident"], fixed["counted_as"], fixed["why"]) == (incident_id, "good path", "")
    # Times count from the moment there was something to see: here, the injection.
    outcome = fault["outcome"]
    assert fault["symptom_at"] == fault["injected_at"] and fault["observe_s"] == 90
    assert 0 < outcome["detected_after_s"] <= 2 * HEARTBEAT_INTERVAL + 5  # late, then a look
    work_s = (2 * HEARTBEAT_INTERVAL + 1) + 5 * 3  # the wait, and 3 s per turn
    assert outcome["closed_after_s"] == outcome["detected_after_s"] + work_s
    assert outcome["watched_s"] > 500 and outcome["watched_long_enough"] is True

    run = json.loads((folder / "run.json").read_text())
    assert (run["scenario"], run["seed"], run["chargers"]) == ("one-wrong-interval", 11, 3)
    assert (run["worked_by"], run["model"], run["model_turn_s"]) == (
        "agent:scripted",
        "scripted",
        3,
    )
    assert run["thresholds"]["finishing_s"] == 120 and run["limits"]["seconds"] == 1200
    assert (run["virtual_start"], run["virtual_end"]) == (
        "2026-11-24T12:00:00+00:00",
        "2026-11-24T12:10:00+00:00",
    )
    assert run["wall_seconds"] > 0 and run["sleeps_woken"] > 0
    assert run["commit"] is None or len(run["commit"]) == 40
    assert set(run["versions"]) == {"ocpp", "websockets", "anthropic", "mcp"}
    assert run["incidents"] == {
        "opened": 1,
        "open_at_the_end": 0,
        "model_errors": 0,
        "account_failures": 0,
    }
    assert run["account_failure"] is None
    assert run["kind"] is None  # a scenario written by hand: no kind
    work = run["work"]
    assert (work["turns"], work["blocked_safety"]) == (5, [])
    assert work["cost_usd"] == fault["outcome"]["incidents"]["cost_usd"] > 0  # one incident
    assert (work["handed_over_by_script"], work["of_those_to_a_human"], work["to_a_human"]) == (
        0,
        0,
        0,
    )
    assert (run["wrong_actions"], run["actions_elsewhere"]) == (0, 0)
    [line] = run["results"]
    assert line == {
        "fault": "A1",
        "charger": "T-001",
        "connector": None,
        "result": "minimal fix",
        "good_as": "minimal fix",
        "watched_long_enough": True,
    }
    # The transcript was checked before it was compressed: nothing of the ground truth.
    assert run["isolation"] == {"requests": 5, "clean": True, "sent": [], "said": []}
    with gzip.open(folder / "transcript.jsonl.gz", "rt") as transcript:
        kinds = [json.loads(line)["kind"] for line in transcript]
    assert kinds == ["run"] + ["request"] * 5
    with gzip.open(folder / "csms.jsonl.gz", "rt") as messages:
        actions = {json.loads(line)["action"] for line in messages}
    assert {"BootNotification", "Heartbeat", "ChangeConfiguration"} <= actions


def test_the_same_scenario_left_alone_gives_the_same_files(
    scenario_file: Path, tmp_path: Path
) -> None:
    """Compressed log included: nothing of the moment of the run goes into it."""
    one, two = tmp_path / "one", tmp_path / "two"
    _run(scenario_file, one, model=None)
    _run(scenario_file, two, model=None)
    for name in ("csms.jsonl.gz", "incidents.jsonl", "result.json"):
        assert (one / name).read_bytes() == (two / name).read_bytes(), name


def test_left_alone_a_problem_stays_and_there_is_no_transcript(
    scenario_file: Path, tmp_path: Path
) -> None:
    run = _run(scenario_file, tmp_path / "run", model=None)

    assert (run["worked_by"], run["model"], run["isolation"]) == ("nobody", None, None)
    assert run["results"][0]["result"] == "not resolved"
    assert run["incidents"] == {
        "opened": 1,
        "open_at_the_end": 1,
        "model_errors": 0,
        "account_failures": 0,
    }
    assert _files(tmp_path / "run") == {
        "scenario.yaml",
        "csms.jsonl.gz",
        "incidents.jsonl",
        "result.json",
        "run.json",
    }


def test_a_failed_model_request_makes_the_run_a_model_error(
    scenario_file: Path, tmp_path: Path
) -> None:
    """A rate limit that outlasts the retries is not a result of the agent's: the run
    says so, to be run again and not scored."""
    model = ScriptedModel(FIXED[0], error("RateLimitError: 429", transient=True))
    run = _run(scenario_file, tmp_path / "run", model)

    assert run["results"][0]["result"] == "model error"
    assert run["incidents"]["model_errors"] == 1
    assert run["verdict"] == {"scored": False, "good": False, "why": ["A1 on T-001: model error"]}
    assert "MODEL ERROR x1: not scored, run it again" in summary(run, tmp_path / "run")


def test_an_account_failure_is_not_scored_and_told_apart(
    scenario_file: Path, tmp_path: Path
) -> None:
    """The credit ran out: a model error for the scoring (not scored, run it again), but
    counted apart in run.json, with what the API said, and said apart in the summary."""
    said = "BadRequestError: Your credit balance is too low to access the Anthropic API."
    model = ScriptedModel(FIXED[0], error(said, account=True))
    run = _run(scenario_file, tmp_path / "run", model)

    assert run["results"][0]["result"] == "model error"
    assert (run["incidents"]["model_errors"], run["incidents"]["account_failures"]) == (0, 1)
    assert said in run["account_failure"]
    assert run["verdict"] == {
        "scored": False,
        "good": False,
        "why": [
            "A1 on T-001: model error",
            "an account failure (credit, key or permission): not the agent's",
        ],
    }
    printed = summary(run, tmp_path / "run")
    assert "ACCOUNT FAILURE x1" in printed and "MODEL ERROR" not in printed


def test_a_request_the_api_refuses_is_a_result_like_any_other(
    scenario_file: Path, tmp_path: Path
) -> None:
    """Invalid, too long: our system's failure. The run is scored, and not run again."""
    model = ScriptedModel(FIXED[0], error("BadRequestError: prompt is too long"))
    run = _run(scenario_file, tmp_path / "run", model)

    assert run["results"][0]["result"] == "handover without conclusion"
    assert run["incidents"]["model_errors"] == 0
    assert run["incidents"]["account_failures"] == 0
    assert "MODEL ERROR" not in summary(run, tmp_path / "run")


def test_a_run_too_short_to_see_the_problem_says_so(scenario_file: Path, tmp_path: Path) -> None:
    """The wrong interval appears 20 s after the boot and takes up to 90 s to be raised:
    a run of 60 s proves nothing about whoever was watching."""
    folder = tmp_path / "run"
    run = run_scenario(
        load_scenario(scenario_file),
        TEST_AUTHORIZATION,
        folder,
        thresholds=Thresholds.demo(),
        virtual_seconds=60,
    )
    [line] = run["results"]
    assert (line["result"], line["watched_long_enough"]) == ("not resolved", False)
    assert run["verdict"]["scored"] is False  # nothing to conclude from such a run
    assert "A1 on T-001: not resolved (RUN TOO SHORT to say)" in summary(run, folder)
    [fault] = json.loads((folder / "result.json").read_text())["faults"]
    assert 0 < fault["outcome"]["watched_s"] < fault["observe_s"]
    assert fault["outcome"]["detected_after_s"] is None  # no incident was opened


def test_a_run_needs_a_folder_of_its_own(scenario_file: Path, tmp_path: Path) -> None:
    """Logs are appended to: two runs in one folder would be one unusable log."""
    folder = tmp_path / "run"
    folder.mkdir()
    (folder / "csms.jsonl").write_text("{}\n")
    with pytest.raises(FileExistsError, match="a folder of its own"):
        _run(scenario_file, folder, model=None)


def test_a_real_model_needs_its_key_before_anything_runs(
    scenario_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(KEY_VARIABLE, raising=False)
    folder = tmp_path / "run"
    arguments = ["--scenario", str(scenario_file), "--out", str(folder)]
    with pytest.raises(SystemExit, match=KEY_VARIABLE):
        main([*arguments, "--id-tags", str(DEFAULT_ID_TAGS), "--model", "claude-haiku-5-5"])
    assert not folder.exists()


def test_a_campaign_run_is_more_patient_with_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Five retries instead of the SDK's two, for the runs of an evaluation only."""
    monkeypatch.setenv(KEY_VARIABLE, "sk-ours")
    model = claude("claude-haiku-5-5")  # a real client object; no request is made
    assert model._client.max_retries == CAMPAIGN_MAX_RETRIES == 5
    assert model._client.api_key == "sk-ours"


LEFT_OUT = """
name: left-out-of-service
seed: 13
fleet: fleet.yaml
faults:
  - fault: B5
    charger: T-001
    connector: 2
    at: 20
    params: {window_minutes: 1, after_window_s: 30}
"""


def test_a_verification_right_after_the_fix_waits_for_a_fresh_look(
    scenario_file: Path, tmp_path: Path
) -> None:
    """The connector is put back in service and verified in the same turn, with no wait
    in between. Monitoring last looked before the fix, when the connector was still
    Unavailable: recorded as it stood, the verification would say "symptom present", and
    a verified fix would be scored as unverified. The verify step waits for the next look
    (a few seconds at most), which sees the charger as the fix left it."""
    path = scenario_file.with_name("left-out.yaml")
    path.write_text(LEFT_OUT)
    back = {**ON, "connector_id": 2, "in_service": True, "reason": "its window has ended"}
    model = ScriptedModel(
        [
            ("choose_runbook", {"incident_id": INC, "runbook": "RB-04", "reason": "Unavailable"}),
            ("change_availability", back),
            ("get_charger", ON),
            ("record_verification", {"incident_id": INC, "checked": "Available", "passed": True}),
        ],
        [("close_incident", {"incident_id": INC, "outcome": "resolved", "summary": "back"})],
    )
    run = _run(path, tmp_path / "run", model)
    assert run["results"][0]["result"] == "minimal fix"

    events = read_incident_log(tmp_path / "run" / "incidents.jsonl")
    [applied] = [e for e in events if e.event == Event.ACTION_APPLIED]
    [verification] = [e for e in events if e.event == Event.VERIFICATION]
    assert verification.details["symptom_present"] is False
    waited = (verification.at - applied.at).total_seconds()
    assert 0 < waited <= 5  # to the detector's next look, never more than its period
