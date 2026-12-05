"""The escalation review (eval/review.py): which escalations are drawn and how, what the
sheet shows and what it hides, the form joined to the key, and H5 from it. Run folders
are faked (campaign_helpers); their incident logs are written by the real IncidentLog."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from campaign_helpers import FakeLaunch, action, fault, scenario_set
from ocpp_ops.agent.incidents import Closure, EscalationCause, Event, IncidentLog, Symptom
from ocpp_ops.eval.campaign import AGENT, HYBRID, SCRIPT, Job, Plan, run_campaign
from ocpp_ops.eval.generator import DEV_SEED
from ocpp_ops.eval.results import write
from ocpp_ops.eval.review import (
    CRITERIA,
    JOINED,
    KEY,
    SCORES,
    SHEET,
    ScoresError,
    draw,
    join,
    main,
    pool,
    review_seed,
    write_review,
)
from ocpp_ops.eval.tally import load
from ocpp_ops.virtual_time import FakeClock

MODEL, OTHER = "claude-haiku-5-5", "claude-sonnet-5-5"
FAULTED = "connector 1 Faulted (GroundFailure)"
AT = "2026-11-24T12:05:00+00:00"  # when every escalation below is made (FakeClock + 300 s)
# Per scenario: its kind, the problem placed, the family its escalation names. The script
# has no rule for the held-out one: it hands it over instead of escalating.
SCENARIOS = {
    "s-1": ("single", "B2", "connector hardware failure"),
    "s-2": ("single", "B7", "intermittent connector failure"),
    "s-3": ("single", "C5", "meter failure"),
    "s-4": ("single", "N6", "other"),
    "s-5": ("held-out", "C6", "other"),
    "s-6": ("pair", "B2", "connector hardware failure"),
}


def _diagnosis(actor: str, family: str) -> str:
    if actor == "script":
        return f"connector 1 of CP-001: {family}. Faulted (GroundFailure) since 12:00:00."
    return f"CP-001, connector 1, looks like a {family}: please send somebody to check it."


def _log(actor: str, family: str | None, handed_first: bool = False) -> Callable[[Path], None]:
    """An incident on CP-001 connector 1: raised, an unlock tried, then escalated after
    5 minutes (`family` None: handed over by the script instead). `handed_first`: as in
    the hybrid arm, the script handed it over first and it was reopened for the agent."""

    def write_log(folder: Path) -> None:
        clock = FakeClock()
        with IncidentLog(folder / "incidents.jsonl", clock) as log:
            evidence = {"status": "Faulted", "error_code": "GroundFailure"}
            key = ("CP-001", 1, Symptom.FAULTED)
            incident = log.open(key, FAULTED, evidence, "any Faulted status")
            clock.advance(60)
            if handed_first:
                log.hand_over(incident.id, "script", EscalationCause.NO_RULE, "no row fits")
                log.reopen(incident.id, "handed over by the level-1 script", actor="script")
            log.record(incident.id, Event.ACTION_APPLIED, actor, action="unlock_connector",
                       parameters={"connector_id": 1}, answer="UnlockFailed")  # fmt: skip
            if family is None:
                log.hand_over(incident.id, "script", EscalationCause.NO_RULE, "no row fits")
                return
            clock.advance(240)
            sent = {"family": family, "connector_id": 1}
            log.record(incident.id, Event.ACTION_APPLIED, actor, action="escalate",
                       parameters=sent, answer="recorded")  # fmt: skip
            log.escalate(incident.id, actor, family, _diagnosis(actor, family))
            log.close(incident.id, actor, Closure.ESCALATED, "a technician is needed")

    return write_log


def _decide(job: Job, attempt: int) -> dict[str, Any]:
    kind, fault_id, family = SCENARIOS[job.scenario]
    script = job.arm == SCRIPT
    actor = "script" if script else f"agent:{job.model}"
    escalates = not (script and fault_id == "C6")
    counted = [action(f"Escalation connector 1: {family}", at=AT)] if escalates else []
    placed = fault(fault_id, connector=1, incidents=["INC-0001"], actions=counted,
                   drawn={"id_tag": "TAG-0001", "error_code": "GroundFailure"},
                   expected="escalate")  # fmt: skip
    return {
        "kind": kind,
        "handed_over": int(not escalates),
        "faults": [placed],
        "incidents": _log(actor, family if escalates else None, handed_first=job.arm == HYBRID),
    }


@pytest.fixture
def campaign_folder(tmp_path: Path) -> Path:
    """The script, the agent (2 repetitions), script then agent (run on s-5 only, copied
    elsewhere) and the model to compare with on the hard scenarios."""
    kinds = {name: kind for name, (kind, _, _) in SCENARIOS.items()}
    plan = Plan.of(scenario_set(tmp_path / "set", kinds), MODEL, OTHER, repetitions=2)
    out = tmp_path / "campaign"
    run_campaign(plan, out, run_it=FakeLaunch(_decide), say=lambda line: None)
    return out


def _items_text(sheet_text: str) -> str:
    return sheet_text[sheet_text.index("## E-01") :]


def test_the_pool_is_the_script_s_and_the_campaign_model_s_escalations(
    campaign_folder: Path,
) -> None:
    """Not the model to compare with, not the hybrid runs copied from the script's, not
    a handover without a conclusion."""
    items = pool(load(campaign_folder))
    script = sorted(item.run.split("/")[2] for item in items if item.writer == "script")
    assert script == ["s-1", "s-2", "s-3", "s-4", "s-6"]  # s-5 was handed over
    agent = [item for item in items if item.writer == "agent"]
    assert len(agent) == 6 * 2 + 2  # agent alone everywhere, script then agent on s-5
    assert {(item.arm, item.model) for item in agent} == {(AGENT, MODEL), (HYBRID, MODEL)}
    assert all(item.connector == 1 and item.charger == "CP-001" for item in items)


def test_the_draw_is_stratified_with_the_held_out_types_and_reproducible(
    campaign_folder: Path,
) -> None:
    items = pool(load(campaign_folder))
    chosen = draw(items, 7, {"script": 3, "agent": 6})
    script = [item for item in chosen if item.writer == "script"]
    agent = [item for item in chosen if item.writer == "agent"]
    assert (len(script), len(agent)) == (3, 6)
    assert len({item.family for item in script}) == 3  # one per stratum before a second
    # The held-out type first, then every (arm, family) stratum of the agent's.
    assert any(item.held_out == ("C6",) for item in agent)
    assert {item.stratum for item in agent} == {item.stratum for item in items
                                                if item.writer == "agent"}  # fmt: skip
    assert draw(items, 7, {"script": 3, "agent": 6}) == chosen
    assert draw(items, 8, {"script": 3, "agent": 6}) != chosen
    # A quota larger than the pool takes all of it.
    assert len(draw(items, 7, {"script": 30, "agent": 0})) == 5


def test_the_sheet_shows_what_the_technician_got_hides_who_wrote_it(
    campaign_folder: Path, tmp_path: Path
) -> None:
    out = tmp_path / "review"
    chosen = write_review(campaign_folder, out, 1, "seed 1", {"script": 3, "agent": 6})
    text = (out / SHEET).read_text()
    assert text.count("\n## E-") == 9 and "## E-09" in text
    assert "blinding between the script and the agent is partial" in text  # the header

    items = _items_text(text)
    # Nothing on the items says the arm, the model or who wrote it: not the actor, not
    # the folder, not the incident id, not the script's handover and its reopening.
    for hidden in ("script", "agent", "hybrid", "claude", "rep-", "INC-", "handed over",
                   "no row fits"):  # fmt: skip
        assert hidden not in items.lower()

    first = chosen[0]
    one = items[: items.index("## E-02")]
    assert f"Family: *{first.family}*" in one and "Charger CP-001, connector 1." in one
    assert f"> {first.diagnosis}" in one
    assert (
        "12:00:00 monitoring raised: connector 1 Faulted (GroundFailure) (status Faulted; "
        "error_code GroundFailure; rule: any Faulted status)"
    ) in one
    assert "12:01:00 unlock_connector (connector_id=1): UnlockFailed" in one
    assert "12:05:00 escalated, 5 min after the incident was opened" in one
    fault_id = SCENARIOS[first.run.split("/")[2]][1]
    assert f"- {fault_id}, " in one and "Cause: " in one
    assert "Drawn for this run: error_code=GroundFailure" in one  # never the tag
    assert "The scoring counted this escalation as: good path" in one

    hidden_key = json.loads((campaign_folder / KEY).read_text())
    assert [item["id"] for item in hidden_key["items"]] == [f"E-{n:02d}" for n in range(1, 10)]
    assert hidden_key["items"][0]["run"] == first.run and hidden_key["review_seed"] == (
        review_seed(1)
    )
    assert "diagnosis" not in hidden_key["items"][0]
    # The form: one entry per item, three criteria and a note, nothing filled in.
    form = yaml.safe_load((out / SCORES).read_text())
    assert form["E-01"] == {"right_symptom": None, "evidence_cited": None, "clear_ask": None,
                            "note": ""}  # fmt: skip
    # Drawn again, the same sheet; never over a sheet that may have been scored.
    again = tmp_path / "again"
    write_review(campaign_folder, again, 1, "seed 1", {"script": 3, "agent": 6})
    assert (again / SHEET).read_bytes() == (out / SHEET).read_bytes()
    with pytest.raises(FileExistsError):
        write_review(campaign_folder, out, 1, "seed 1")


def _fill(out: Path, campaign_folder: Path, by_writer: dict[str, dict[str, bool]]) -> Path:
    """Answer the form: the same answers for every item of a writer."""
    hidden_key = json.loads((campaign_folder / KEY).read_text())
    answers = {
        item["id"]: {**by_writer[item["writer"]], "note": "seen"} for item in hidden_key["items"]
    }
    (out / SCORES).write_text(yaml.safe_dump(answers), encoding="utf-8")
    return out / SCORES


@pytest.mark.parametrize(
    ("agent", "h5"),
    [
        ({"right_symptom": True, "evidence_cited": True, "clear_ask": True}, "supported"),
        ({"right_symptom": True, "evidence_cited": False, "clear_ask": True}, "not supported"),
    ],
    ids=["higher on both", "the same on evidence: not higher"],
)
def test_the_scores_joined_to_the_key_give_h5(
    campaign_folder: Path, tmp_path: Path, agent: dict[str, bool], h5: str
) -> None:
    out = tmp_path / "review"
    write_review(campaign_folder, out, 1, "seed 1", {"script": 3, "agent": 6})
    script = {"right_symptom": True, "evidence_cited": False, "clear_ask": False}
    document = join(campaign_folder, _fill(out, campaign_folder, {"script": script,
                                                                  "agent": agent}))  # fmt: skip
    assert document["summary"]["script"]["clear_ask"] == {"yes": 0, "of": 3}
    assert document["summary"]["agent"]["right_symptom"] == {"yes": 6, "of": 6}
    assert json.loads((campaign_folder / JOINED).read_text()) == document

    printed = write(campaign_folder)
    [line] = [line for line in printed.splitlines() if line.startswith("| H5 |")]
    assert line.startswith(f"| H5 | {h5} | ")
    assert "clear ask: agent 6/6 (100%), script 0/3 (0%)" in line
    review = printed[printed.index("## Escalation review") :]
    assert "| script | 3/3 (100%) | 0/3 (0%) | 0/3 (0%) |" in review
    assert "blinding between the script and the agent is partial" in review


def test_a_form_that_does_not_match_the_key_is_refused(
    campaign_folder: Path, tmp_path: Path
) -> None:
    out = tmp_path / "review"
    write_review(campaign_folder, out, 1, "seed 1", {"script": 1, "agent": 1})
    with pytest.raises(ScoresError, match="answer yes or no: E-01 right_symptom"):
        join(campaign_folder, out / SCORES)  # nothing filled in
    answers = {f"E-0{n}": dict.fromkeys(CRITERIA, True) for n in (1, 2, 3)}
    (out / SCORES).write_text(yaml.safe_dump(answers), encoding="utf-8")
    with pytest.raises(ScoresError, match="not the key's"):
        join(campaign_folder, out / SCORES)
    assert not (campaign_folder / JOINED).exists()


def test_the_seed_comes_from_the_test_seed_or_the_public_dev_seed(
    campaign_folder: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The review of the test set is drawn from the test seed, which exists only after
    the freeze; it differs from that seed, so that the draw and the set are unrelated."""
    record = tmp_path / "drand.json"
    record.write_text(json.dumps({"test_seed": 123456}))
    main(["draw", str(campaign_folder), "--out", str(tmp_path / "test"), "--seed-record",
          str(record)])  # fmt: skip
    hidden_key = json.loads((campaign_folder / KEY).read_text())
    assert hidden_key["review_seed"] == review_seed(123456) != 123456
    assert hidden_key["seed_from"] == f"test seed in {record}"
    assert "30 escalations" not in capsys.readouterr().out  # the pool is smaller
    main(["draw", str(campaign_folder), "--out", str(tmp_path / "dev"), "--dev"])
    assert json.loads((campaign_folder / KEY).read_text())["review_seed"] == review_seed(DEV_SEED)
    with pytest.raises(SystemExit, match="exists"):
        main(["draw", str(campaign_folder), "--out", str(tmp_path / "dev"), "--dev"])
