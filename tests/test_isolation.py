"""The isolation guard on a model's transcript (eval/isolation.py): what counts as
sent, what counts as the model's own words, and the re-check of a campaign already run
(eval/recheck.py)."""

import gzip
import json
from pathlib import Path
from typing import Any

import pytest

from campaign_helpers import write_run
from ocpp_ops.agent.views import _short
from ocpp_ops.eval import recheck
from ocpp_ops.eval.campaign import AGENT
from ocpp_ops.eval.isolation import check_transcript, ground_truth_in
from ocpp_ops.eval.run import RUN

MODEL = "claude-haiku-5-5"
# What the model writes when it closes an incident: an engine word in its own words, with
# a character JSON escapes (the dash) before it.
SUMMARY = (
    "Seen before — in this scenario: connector 1 Finishing since 12:07 with NoError, "
    "the driver left the cable on the vehicle; nothing to do."
)


def _transcript(*requests: tuple[Any, Any]) -> str:
    """A transcript as agent/transcript.py writes it. Each request: (what the model was
    sent: a tool result's value, or None; the summary it then wrote, or None)."""
    lines: list[dict[str, Any]] = [
        {"kind": "run", "model": MODEL, "effort": "medium", "system": "Rules.", "tools": []}
    ]
    for turn, (shown, summary) in enumerate(requests, start=1):
        # As the agent loop sends a result: compact JSON, then the budget line.
        content = f"{json.dumps(shown, separators=(',', ':'))}\n[used so far: turn {turn}/15]"
        result = {"type": "tool_result", "tool_use_id": f"t{turn}", "content": content}
        calls = []
        if summary is not None:
            arguments = {"incident_id": "INC-0001", "summary": summary}
            calls = [{"id": f"c{turn}", "name": "close_incident", "arguments": arguments}]
        lines.append(
            {
                "kind": "request",
                "turn": turn,
                "sent": [{"role": "user", "content": [result]}],
                "reply": {"text": "", "blocks": [], "tool_calls": calls},
            }
        )
    return "".join(json.dumps(line) + "\n" for line in lines)


# --- The words -----------------------------------------------------------------------------


def test_fault_is_operator_vocabulary() -> None:
    assert ground_truth_in("No lock fault reported. Meter faults: none. Faulted 3 times.") == []


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("B5 on A-002", ["B5"]),
        ("injected at 12:00", ["injected"]),
        ("after the injection", ["injection"]),
        ("in this scenario", ["scenario"]),
        ("from the ground truth", ["ground truth"]),
        ("ground_truth/", ["ground_truth"]),
        ("FaultEngine", ["FaultEngine"]),
        ("a quiet charger", ["quiet"]),
    ],
)
def test_the_simulators_own_words_are_still_found(text: str, found: list[str]) -> None:
    assert ground_truth_in(text) == found


# --- What the model wrote, read back to it -------------------------------------------------


def _history(summary: str) -> dict[str, Any]:
    """The incident history as a tool shows it: the summary the model wrote."""
    return {"incidents": [{"incident": "INC-0001", "summary": summary}], "shown": "1 shown"}


def _payload(summary: str) -> dict[str, Any]:
    """A message history: the escalation's payload too long, cut as JSON text."""
    text = json.dumps({"family": "other", "diagnosis": summary}, separators=(",", ":"))
    return {"messages": [{"action": None, "payload": f"{text[:100]}… ({len(text)} characters)"}]}


@pytest.mark.parametrize(
    "shown",
    [_history(SUMMARY), _history(_short(SUMMARY, 70)), _payload(SUMMARY)],
    ids=["whole", "cut short", "inside a JSON text"],
)
def test_the_models_own_words_read_back_are_not_a_leak(shown: dict[str, Any]) -> None:
    check = check_transcript(_transcript(({"ok": True}, SUMMARY), (shown, None)))
    assert check.sent == ()
    assert check.said == ("scenario", "scenario")  # written, then read back


def test_words_sent_before_the_model_wrote_them_are_a_leak() -> None:
    """The model repeating what it was told does not make what it was told its own."""
    check = check_transcript(_transcript((_history(SUMMARY), SUMMARY)))
    assert (check.sent, check.said) == (("scenario",), ("scenario",))


def test_the_word_alone_written_by_the_model_is_not_enough() -> None:
    """Only a stretch of its own text makes a word the model's: a word it used once does
    not excuse the same word in our text."""
    check = check_transcript(
        _transcript(({"ok": True}, "scenario"), ({"note": "planted in the scenario"}, None))
    )
    assert (check.sent, check.said) == (("scenario",), ("scenario",))


def test_a_scenario_name_read_back_is_the_models_too() -> None:
    summary = f"Closed; the operator calls this site dev-001 in the tickets, {SUMMARY}"
    text = _transcript(({"ok": True}, summary), (_history(summary), None))
    assert check_transcript(text, ["dev-001"]).sent == ()
    assert "dev-001" in check_transcript(_transcript((_history(summary), None)), ["dev-001"]).sent


# --- The re-check of a campaign ------------------------------------------------------------


def _run(out: Path, scenario: str, isolation: dict[str, Any] | None, transcript: str) -> Path:
    folder = out / AGENT / MODEL / scenario / "rep-1"

    def files(path: Path) -> None:
        with gzip.open(path / "transcript.jsonl.gz", "wt", encoding="utf-8") as packed:
            packed.write(transcript)

    write_run(folder, isolation=isolation, files=files)
    return folder


def test_recheck_rewrites_the_runs_whose_check_changed_then_the_tables(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    echo = _transcript(({"ok": True}, SUMMARY), (_history(SUMMARY), None))
    first = {"requests": 2, "clean": False, "sent": ["scenario"], "said": ["scenario"]}
    flagged = _run(tmp_path, "dev-001", first, echo)
    clean = check_transcript(_transcript(({"ok": True}, "done"))).record()
    untouched = _run(tmp_path, "dev-002", clean, _transcript(({"ok": True}, "done")))
    before = (untouched / RUN).read_bytes()
    aside = tmp_path / AGENT / MODEL / "dev-003" / "rep-1.model-error-1"  # not in the tables
    write_run(aside, isolation=first)

    recheck.main([str(tmp_path)])

    run = json.loads((flagged / RUN).read_text())
    assert run["isolation"] == {
        "requests": 2,
        "clean": True,
        "sent": [],
        "said": ["scenario", "scenario"],
    }
    assert run["isolation_rechecked"]["before"] == first
    assert (untouched / RUN).read_bytes() == before
    assert json.loads((aside / RUN).read_text())["isolation"] == first
    printed = capsys.readouterr().out
    assert "Verdict changed in 1:\n- agent/claude-haiku-5-5/dev-001/rep-1: " in printed
    assert "LEAK (scenario) -> clean" in printed
    results = (tmp_path / "results.md").read_text()
    assert "isolation check failed" not in results and "(n=2)" in results  # both runs in

    recheck.main([str(tmp_path)])
    assert capsys.readouterr().out == "Isolation check: no run changed.\n"


def test_recheck_needs_a_folder(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="no folder"):
        recheck.main([str(tmp_path / "nowhere")])
