"""`make e2e`: the commands it launches, the folder it writes, the summary it prints, and the
key it needs. No model is called: the launcher is replaced by one that writes result files."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from ocpp_ops.eval.e2e import DURATION_S, SCENARIOS, Row, command, isolation, main, rows, table
from ocpp_ops.eval.isolation import check_transcript, ground_truth_in, ground_truth_in_jsonl
from ocpp_ops.faults.scenario import load_scenario

ROOT = Path(__file__).parent.parent
HAIKU = "claude-haiku-5-5"


def test_the_four_scenarios_exist_and_b5_has_a_window_that_ends_in_the_run() -> None:
    assert SCENARIOS == (
        "a1-wrong-heartbeat",
        "b1-software-faulted",
        "b5-left-unavailable-short-window",
        "n2-planned-maintenance",
    )
    loaded = {name: load_scenario(ROOT / "scenarios" / f"{name}.yaml") for name in SCENARIOS}
    # The isolation check looks for these names: they are the scenarios' own.
    assert [found.scenario.name for found in loaded.values()] == list(SCENARIOS)
    [b5] = loaded["b5-left-unavailable-short-window"].scenario.faults
    # Unavailable at 20 s, window over at 80 s, incident at about 140 s: well inside a run.
    assert b5.at + 60 * int(b5.params["window_minutes"]) + 120 < DURATION_S / 2


def test_a_run_is_the_fleet_cli_with_the_agent(tmp_path: Path) -> None:
    scenario = tmp_path / "scenarios" / "a1-wrong-heartbeat.yaml"
    assert command(scenario, HAIKU, tmp_path / "run" / "a1", 480) == [
        sys.executable, "-m", "ocpp_ops.fleet",
        "--scenario", str(scenario),
        "--agent", "--model", HAIKU,
        "--approver", "simulated",
        "--thresholds", "demo",
        "--duration", "480",
        "--port", "0",
        "--log-dir", str(tmp_path / "run" / "a1" / "logs"),
        "--ground-truth-dir", str(tmp_path / "run" / "a1" / "truth"),
    ]  # fmt: skip


def _result(result: str, **worked: Any) -> dict[str, Any]:
    incidents = {
        "incidents": ["INC-0001"], "closures": ["resolved"], "handover": None,
        "blocked_safety": [], "blocked_process": [], "approvals": {}, "approvals_unanswered": 0,
        "turns": 7, "tokens": 61_250, "cost_usd": 0.0123, "seconds": 95.0, "queue_wait_s": 3.0,
    } | worked  # fmt: skip
    return {
        "faults": [{"outcome": {"result": result, "wrong_actions": [], "incidents": incidents}}]
    }


def _write(run_dir: Path, name: str, document: dict[str, Any]) -> None:
    folder = run_dir / name / "truth"
    folder.mkdir(parents=True)
    (folder / f"{name}-20261201T120000Z.json").write_text(json.dumps(document))


def test_the_summary_table(tmp_path: Path) -> None:
    _write(tmp_path, SCENARIOS[0], _result("minimal fix", blocked_process=["too_early_to_verify"]))
    _write(
        tmp_path,
        SCENARIOS[1],
        _result("handover on limit", closures=[], handover="turn limit", turns=15, cost_usd=0.2,
                blocked_safety=["reset_with_active_transaction", "reset_already_tried"]),
    )  # fmt: skip
    nobody = {"faults": [{"outcome": {"result": "not resolved", "wrong_actions": ["x"]}}]}
    _write(tmp_path, SCENARIOS[2], nobody)  # no incident was worked
    found = rows(tmp_path, {SCENARIOS[3]: 1})

    assert found[0] == Row(
        SCENARIOS[0], "minimal fix", "resolved", 7, 61_250, 0.0123, 95.0, 3.0, "0 / 1", 0
    )
    assert (found[1].closed_as, found[1].blocked) == ("turn limit", "2 / 0")
    assert found[2] == Row(SCENARIOS[2], "not resolved", wrong_actions=1)
    assert found[3].result == ("no result file (exit code 1): see n2-planned-maintenance/run.out")
    text = table(found, HAIKU)
    lines = text.splitlines()
    assert lines[0] == f"Model: {HAIKU}"
    assert [cell.strip() for cell in lines[2].strip("|").split("|")] == [
        "Scenario", "Result", "Closed as", "Turns", "Tokens", "Cost", "Work", "Queue",
        "Blocked (safety / process)", "Wrong actions",
    ]  # fmt: skip
    first = [cell.strip() for cell in lines[4].strip("|").split("|")]
    assert first == [
        SCENARIOS[0],
        "minimal fix",
        "resolved",
        "7",
        "61,250",
        "$0.0123",
        "95 s",
        "3 s",
        "0 / 1",
        "0",
    ]
    total = [cell.strip() for cell in lines[-1].strip("|").split("|")]
    assert total[:6] == ["Total", "", "", "22", "122,500", "$0.2123"]
    assert len({len(line) for line in lines[2:]}) == 1  # aligned


def test_make_e2e_needs_the_key_before_it_starts_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OCPP_OPS_ANTHROPIC_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-ours")

    async def never(*arguments: Any) -> dict[str, int]:
        raise AssertionError("nothing must be launched without the key")

    with pytest.raises(SystemExit, match="make e2e: a real model needs an Anthropic API key"):
        main(["--model", HAIKU, "--out", str(tmp_path)], launch=never)
    assert list(tmp_path.iterdir()) == []


def test_a_whole_e2e_run_with_a_stand_in_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One folder per model and run, a result per scenario, the table printed and kept; and
    the key is neither printed nor written."""
    monkeypatch.setenv("OCPP_OPS_ANTHROPIC_KEY", "sk-very-secret-key")
    launched: list[tuple[str, float]] = []

    async def launch(model: str, run_dir: Path, scenarios: Path, duration: float) -> dict[str, int]:
        launched.append((model, duration))
        for name in SCENARIOS:
            _write(run_dir, name, _result("minimal fix"))
        return dict.fromkeys(SCENARIOS, 0)

    main(["--model", HAIKU, "--out", str(tmp_path), "--duration", "60"], launch=launch)

    assert launched == [(HAIKU, 60.0)]
    [run_dir] = (tmp_path / HAIKU).iterdir()
    assert sorted(p.name for p in run_dir.iterdir()) == sorted([*SCENARIOS, "summary.md"])
    printed = capsys.readouterr().out
    assert f"4 runs of 60 s with {HAIKU}, in {run_dir}/" in printed
    assert (run_dir / "summary.md").read_text().strip() in printed
    assert printed.count("minimal fix") == 4 and "$0.0492" in printed  # 4 x 0.0123
    everything = printed + "".join(p.read_text() for p in run_dir.rglob("*") if p.is_file())
    assert "sk-very-secret-key" not in everything


# --- The isolation check on a run's own transcripts ---------------------------------------


def _transcript(
    run_dir: Path, name: str, *requests: tuple[str, str], system: str = "Rules."
) -> None:
    """A transcript as agent/transcript.py writes it: (tool result sent, model's words)."""
    lines: list[dict[str, Any]] = [
        {"kind": "run", "model": HAIKU, "effort": "medium", "system": system, "tools": []}
    ]
    for turn, (sent, said) in enumerate(requests, start=1):
        result = {"type": "tool_result", "tool_use_id": f"t{turn}", "content": sent}
        arguments = {"incident_id": "INC-0001", "summary": said}
        lines.append(
            {
                "kind": "request",
                "turn": turn,
                "sent": [{"role": "user", "content": [result]}],
                "reply": {
                    "text": "",
                    # A signature is random characters: it may look like anything.
                    "blocks": [{"type": "thinking", "thinking": said, "signature": "x+A1/B5="}],
                    "tool_calls": [{"id": "c", "name": "close_incident", "arguments": arguments}],
                },
            }
        )
    folder = run_dir / name / "logs"
    folder.mkdir(parents=True)
    text = "".join(json.dumps(line) + "\n" for line in lines)
    (folder / "transcript-20261201T120000Z.jsonl").write_text(text)


def test_the_isolation_check_reads_what_the_model_was_sent(tmp_path: Path) -> None:
    faulted = '{"status":"Faulted","error_code":"ConnectorLockFailure"}'
    _transcript(tmp_path, SCENARIOS[0], (faulted, "Faulted, a software code"), (faulted, "done"))
    # The model's own vocabulary is not a leak, and is shown apart.
    _transcript(tmp_path, SCENARIOS[1], (faulted, "nothing new, as in the last scenario"))
    text, clean = isolation(tmp_path)
    assert clean and text.splitlines() == [
        "Isolation check (what the model was sent, read back from each transcript):",
        f"- {SCENARIOS[0]}: 2 requests, nothing of the ground truth",
        f"- {SCENARIOS[1]}: 1 request, nothing of the ground truth; in the model's own words "
        "(not a leak): scenario x2",
        f"- {SCENARIOS[2]}: no transcript",
        f"- {SCENARIOS[3]}: no transcript",
    ]


@pytest.mark.parametrize(
    ("sent", "system", "found"),
    [
        ("Seen:\nquiet charger", "Rules.", "quiet x1"),  # right after a newline
        ("planted: B5 on connector 2", "Rules.", "B5 x1"),
        ("from N2-Planned-Maintenance.yaml", "Rules.", "N2 x1, n2-planned-maintenance x1"),
        ("nothing", "Rules for this scenario.", "scenario x1"),  # in the system prompt
    ],
)
def test_the_isolation_check_finds_a_leak(
    tmp_path: Path, sent: str, system: str, found: str
) -> None:
    _transcript(tmp_path, SCENARIOS[0], ("fine", "fine"), (sent, "fine"), system=system)
    text, clean = isolation(tmp_path)
    assert not clean
    assert text.splitlines()[1] == f"- {SCENARIOS[0]}: 2 requests, LEAK: {found}"


def test_a_word_after_a_newline_is_found_in_a_jsonl_log() -> None:
    """Why logs are checked on their decoded strings: in JSON text the word is glued to
    the newline's escape."""
    log = json.dumps({"detail": "Seen:\nquiet charger"}) + "\n"
    assert ground_truth_in(log) == []  # the hole
    assert ground_truth_in_jsonl(log) == ["quiet"]
    check = check_transcript(json.dumps({"kind": "run", "system": "a\nscenario", "tools": []}))
    assert (check.requests, check.sent, check.said) == (0, ("scenario",), ())


def test_make_e2e_prints_the_check_under_the_table_and_fails_on_a_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("OCPP_OPS_ANTHROPIC_KEY", "sk-very-secret-key")

    def launcher(sent_to_the_first: str) -> Any:
        async def launch(model: str, run_dir: Path, scenarios: Path, duration: float) -> Any:
            for name in SCENARIOS:
                _write(run_dir, name, _result("minimal fix"))
                sent = sent_to_the_first if name == SCENARIOS[0] else "fine"
                _transcript(run_dir, name, (sent, "fine"))
            return dict.fromkeys(SCENARIOS, 0)

        return launch

    main(["--model", HAIKU, "--out", str(tmp_path / "clean")], launch=launcher("fine"))
    printed = capsys.readouterr().out
    assert printed.index("| Total") < printed.index("Isolation check")
    assert printed.count("1 request, nothing of the ground truth") == 4
    [run_dir] = (tmp_path / "clean" / HAIKU).iterdir()
    assert (run_dir / "summary.md").read_text().strip() in printed

    with pytest.raises(SystemExit, match="the isolation check failed"):
        main(["--model", HAIKU, "--out", str(tmp_path / "leak")], launch=launcher("injected"))
    printed = capsys.readouterr().out
    assert f"- {SCENARIOS[0]}: 1 request, LEAK: injected x1" in printed  # shown before failing
