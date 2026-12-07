"""The campaign runner (eval/campaign.py): every run of a set for the three arms, one
process per run, resumable, model errors run again a bounded number of times, a cap on
what the model runs cost. Runs are faked here (campaign_helpers.FakeLaunch): what is
tested is which runs are made, kept, copied or set aside, never a run itself."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from campaign_helpers import FakeLaunch, scenario_set
from ocpp_ops.eval import campaign, tally
from ocpp_ops.eval.campaign import (
    ACCOUNT_FAILURE,
    AGENT,
    CAMPAIGN,
    COMPARED,
    HYBRID,
    MAX_MODEL_ERRORS,
    SCRIPT,
    Job,
    Options,
    Plan,
    compared,
    launch,
    read_run,
    run_campaign,
    set_aside,
)

MODEL, OTHER = "claude-haiku-5-5", "claude-sonnet-5-5"
KINDS = {"s-1": "single", "s-2": "single", "s-3": "pair", "s-4": "look-alike"}


@pytest.fixture
def plan(tmp_path: Path) -> Plan:
    return Plan.of(scenario_set(tmp_path / "set", KINDS), MODEL, OTHER, repetitions=3)


def _campaign(plan: Plan, out: Path, launch: FakeLaunch, **options: Any) -> dict[str, Any]:
    return run_campaign(plan, out, run_it=launch, say=lambda line: None, **options)


def _jobs(launch: FakeLaunch, arm: str, model: str | None = None) -> list[str]:
    return sorted(
        f"{job.scenario}/rep-{job.repetition}"
        for job in launch.calls
        if (job.arm, job.model) == (arm, model)
    )


def _hands_over_on_s3(job: Job, attempt: int) -> dict[str, Any]:
    """The script hands an incident over on s-3 only."""
    return {"handed_over": int(job.scenario == "s-3")}


def test_a_campaign_has_every_run_of_its_plan(plan: Plan, tmp_path: Path) -> None:
    """The script once per scenario; the agent 3 times; the comparison model once, on the
    pair and the look-alike only; script then agent 3 times where the script handed
    something over, and elsewhere 3 copies of the script's run, never launched."""
    out, fake = tmp_path / "out", FakeLaunch(_hands_over_on_s3)
    document = _campaign(plan, out, fake)

    every = ["s-1", "s-2", "s-3", "s-4"]
    assert _jobs(fake, SCRIPT) == [f"{name}/rep-1" for name in every]
    assert _jobs(fake, AGENT, MODEL) == [f"{n}/rep-{r}" for n in every for r in (1, 2, 3)]
    assert _jobs(fake, AGENT, OTHER) == ["s-3/rep-1", "s-4/rep-1"]
    assert _jobs(fake, HYBRID, MODEL) == ["s-3/rep-1", "s-3/rep-2", "s-3/rep-3"]

    for name in ("s-1", "s-2", "s-4"):
        for rep in (1, 2, 3):
            copied = read_run(out / HYBRID / MODEL / name / f"rep-{rep}")
            assert copied is not None
            assert copied["copied_from"] == f"{SCRIPT}/no-model/{name}/rep-1"
            assert (copied["arm"], copied["model"]) == ("script then agent", MODEL)
            # The same result file as the script's, byte for byte.
            script = out / SCRIPT / "no-model" / name / "rep-1" / "result.json"
            copy = out / HYBRID / MODEL / name / f"rep-{rep}" / "result.json"
            assert copy.read_bytes() == script.read_bytes()

    whats = [one["what"] for one in document["runs"]]
    assert (whats.count("done"), whats.count("copied"), len(whats)) == (21, 9, 30)
    on_disk = json.loads((out / CAMPAIGN).read_text())
    assert on_disk["finished_at"] is not None
    assert (on_disk["model"], on_disk["compare"], on_disk["repetitions"]) == (MODEL, OTHER, 3)
    assert on_disk["problems"] == {name: ["A1"] for name in every}
    assert on_disk["scenarios"][2] == {
        "name": "s-3",
        "file": str(tmp_path / "set" / "s-3.yaml"),
        "kind": "pair",
    }


def test_stopped_and_started_again_it_goes_on_where_it_was(plan: Plan, tmp_path: Path) -> None:
    """A run with its run.json is kept; a folder without one (a run that was cut) is
    emptied and run again; copies are not made twice."""
    out = tmp_path / "out"

    def cut_once(job: Job, attempt: int) -> dict[str, Any] | None:
        return None if (job.arm, job.scenario, job.repetition) == (AGENT, "s-2", 2) else {}

    first = _campaign(plan, out, FakeLaunch(cut_once))
    assert [one["what"] for one in first["runs"]].count("failed") == 1
    cut = out / AGENT / MODEL / "s-2" / "rep-2"
    assert cut.is_dir() and read_run(cut) is None

    again = FakeLaunch()
    second = _campaign(plan, out, again)
    assert again.calls == [Job(AGENT, MODEL, "s-2", plan.scenarios[1][1], 2)]
    assert read_run(cut) is not None and not (cut / "csms.jsonl").exists()
    whats = [one["what"] for one in second["runs"]]
    assert (whats.count("kept"), whats.count("done"), whats.count("failed")) == (29, 1, 0)


def test_a_model_error_is_set_aside_and_run_again_a_bounded_number_of_times(
    plan: Plan, tmp_path: Path
) -> None:
    """A model error is not an outcome: the run is kept aside (rep-n.model-error-k) and
    made again; after MAX_MODEL_ERRORS of them, the job is given up and says so."""
    out = tmp_path / "out"

    def api(job: Job, attempt: int) -> dict[str, Any]:
        if job.model == OTHER:
            return {"model_errors": 1, "scored": False}  # down for good
        if (job.arm, job.scenario, job.repetition) == (AGENT, "s-1", 1) and attempt == 1:
            return {"model_errors": 1, "scored": False}  # down once
        return {}

    fake = FakeLaunch(api)
    document = _campaign(plan, out, fake)
    status = {one["folder"]: one["what"] for one in document["runs"]}

    once = out / AGENT / MODEL / "s-1"
    assert status[f"{AGENT}/{MODEL}/s-1/rep-1"] == "done"
    assert [p.name for p in sorted(once.glob("rep-1.model-error-*"))] == ["rep-1.model-error-1"]
    for name in ("s-3", "s-4"):
        assert status[f"{AGENT}/{OTHER}/{name}/rep-1"] == "model error"
        aside = sorted((out / AGENT / OTHER / name).glob("rep-1.model-error-*"))
        assert len(aside) == MAX_MODEL_ERRORS
        assert not (out / AGENT / OTHER / name / "rep-1").exists()
    assert _jobs(fake, AGENT, OTHER).count("s-3/rep-1") == MAX_MODEL_ERRORS

    # Started again, a job given up is not tried again; nothing else is either.
    again = FakeLaunch()
    _campaign(plan, out, again)
    assert again.calls == []


NO_CREDIT = (
    "BadRequestError: Error code: 400 - Your credit balance is too low to access the Anthropic API."
)


def test_an_account_failure_stops_the_model_runs_until_the_campaign_is_started_again(
    plan: Plan, tmp_path: Path
) -> None:
    """The credit runs out: every model run after it would fail the same way. The run
    that hit it is set aside (not among the MAX_MODEL_ERRORS), no model run starts after
    it, the script's runs and copies are all there, and campaign.json says why. Started
    again once the account is put right, the campaign makes what is missing."""
    out = tmp_path / "out"
    failing = (AGENT, MODEL, "s-2", 2)

    def credit_runs_out(job: Job, attempt: int) -> dict[str, Any]:
        if (job.arm, job.model, job.scenario, job.repetition) != failing:
            return _hands_over_on_s3(job, attempt)
        if attempt < MAX_MODEL_ERRORS:  # two model errors first: one attempt left
            return {"model_errors": 1, "scored": False}
        return {"account_failure": NO_CREDIT, "scored": False}

    fake = FakeLaunch(credit_runs_out)
    document = _campaign(plan, out, fake, workers=1)
    status = {one["folder"]: one["what"] for one in document["runs"]}
    job = out / AGENT / MODEL / "s-2" / "rep-2"

    assert status[f"{AGENT}/{MODEL}/s-2/rep-2"] == "account failure"
    assert len(set_aside(job)) == MAX_MODEL_ERRORS - 1
    assert [p.name for p in set_aside(job, ACCOUNT_FAILURE)] == ["rep-2.account-failure-1"]
    assert not job.exists()
    # Model runs: s-1 three times, s-2 rep-1, then s-2 rep-2 three times; nothing after.
    with_a_model = [one for one in fake.calls if one.model is not None]
    assert [f"{one.scenario}/rep-{one.repetition}" for one in with_a_model] == (
        ["s-1/rep-1", "s-1/rep-2", "s-1/rep-3", "s-2/rep-1"] + ["s-2/rep-2"] * 3
    )
    whats = [one["what"] for one in document["runs"]]
    # The agent's 7 other runs, the comparison's 2, script then agent's 3 on s-3.
    assert whats.count("not started (account failure)") == 7 + 2 + 3
    assert len(_jobs(fake, SCRIPT)) == 4 and whats.count("copied") == 9
    assert document["stopped"] == {
        "cause": "account failure",
        "job": f"{AGENT} {MODEL} s-2 rep-2",
        "error": NO_CREDIT,
    }
    assert json.loads((out / CAMPAIGN).read_text())["stopped"] == document["stopped"]
    # The tables count it apart from the model errors.
    tables = tally.load(out)
    column = tally.Column(AGENT, MODEL)
    assert (tables.model_errors[column], tables.account_failures[column]) == (2, 1)

    # Credit added: the same command makes what is missing, the failed job included (two
    # model errors set aside: it is not given up), and nothing else.
    again = FakeLaunch(_hands_over_on_s3)
    second = _campaign(plan, out, again, workers=1)
    assert len(again.calls) == 1 + 12 and all(one.model is not None for one in again.calls)
    status = {one["folder"]: one["what"] for one in second["runs"]}
    assert status[f"{AGENT}/{MODEL}/s-2/rep-2"] == "done"
    assert second["stopped"] is None
    whats = [one["what"] for one in second["runs"]]
    assert (whats.count("kept"), whats.count("done"), len(whats)) == (17, 13, 30)


def test_the_command_says_it_stopped_on_an_account_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = scenario_set(tmp_path / "set", KINDS)
    stopped = {"cause": "account failure", "job": f"{AGENT} {MODEL} s-2 rep-2", "error": NO_CREDIT}

    def fake_campaign(plan: Plan, out: Path, **options: Any) -> dict[str, Any]:
        return {"runs": [], "cost_usd": 0.0, "stopped": stopped}

    monkeypatch.setattr(campaign, "run_campaign", fake_campaign)
    campaign.main(["--set", str(folder), "--out", str(tmp_path / "out")])
    printed = capsys.readouterr().out
    assert "STOPPED on an account failure" in printed and NO_CREDIT in printed


def test_model_runs_stop_at_the_cost_cap(plan: Plan, tmp_path: Path) -> None:
    """Once the model runs have cost the cap, no new one starts; the script's still do.
    What a run set aside cost counts too, and so does what was spent before a restart."""
    out = tmp_path / "out"

    def priced(job: Job, attempt: int) -> dict[str, Any]:
        return {"cost_usd": 0.0 if job.model is None else 0.25}

    fake = FakeLaunch(priced)
    document = _campaign(plan, out, fake, workers=1, max_cost_usd=1.0)
    whats = [one["what"] for one in document["runs"]]
    assert len(_jobs(fake, SCRIPT)) == 4
    assert len([job for job in fake.calls if job.model is not None]) == 4  # 4 x $0.25
    assert whats.count("not started") == 8 + 2  # the agent's other runs, the comparison's
    assert document["cost_usd"] == 1.0

    again = FakeLaunch(priced)
    _campaign(plan, out, again, workers=1, max_cost_usd=1.5)
    assert len(again.calls) == 2  # $1 already spent


def test_the_tables_of_a_campaign_cut_halfway_know_its_plan(plan: Plan, tmp_path: Path) -> None:
    """campaign.json is written before the first run, with no end time."""
    out = tmp_path / "out"

    def stop(job: Job, attempt: int) -> dict[str, Any]:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _campaign(plan, out, FakeLaunch(stop), workers=1)
    record = json.loads((out / CAMPAIGN).read_text())
    assert (record["model"], record["compare"], record["finished_at"]) == (MODEL, OTHER, None)


def test_a_comparison_is_with_another_model(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="the campaign's own"):
        Plan.of(scenario_set(tmp_path / "set", KINDS), MODEL, MODEL, repetitions=3)


def test_the_model_to_compare_with_runs_on_40_hard_scenarios_drawn_from_the_set_seed(
    tmp_path: Path,
) -> None:
    """Drawn among pairs, held-out types and look-alikes with sha256(set seed +
    "/sonnet"): the same set gives the same draw, a subset keeps it, another seed
    changes it. Single problems are never drawn."""
    kinds: dict[str, str | None] = {f"s-{n:03d}": "single" for n in range(30)}
    kinds |= {f"h-{n:03d}": ("pair", "held-out", "look-alike")[n % 3] for n in range(90)}
    folder = scenario_set(tmp_path / "set", kinds, set_seed=1234)
    plan = Plan.of(folder, MODEL, OTHER, repetitions=3)
    drawn = [job.scenario for job in plan.comparison_jobs()]
    assert len(drawn) == COMPARED == 40 and all(name.startswith("h-") for name in drawn)
    assert {job.repetition for job in plan.comparison_jobs()} == {1}
    assert drawn == compared([name for name in kinds if name.startswith("h-")], 1234)
    assert Plan.of(folder, MODEL, OTHER, 3).compared == plan.compared  # reproducible
    other = scenario_set(tmp_path / "other", kinds, set_seed=1235)
    assert Plan.of(other, MODEL, OTHER, 3).compared != plan.compared
    some = [drawn[0], "h-000" if "h-000" not in drawn else "h-001", "s-000"]
    subset = Plan.of(folder, MODEL, OTHER, 3, only=some)
    assert [job.scenario for job in subset.comparison_jobs()] == [drawn[0]]


def test_a_set_with_few_hard_scenarios_or_no_seed_compares_on_all_of_them(tmp_path: Path) -> None:
    kinds = {"p-1": "pair", "p-2": "look-alike", "s-1": "single"}
    with_seed = Plan.of(scenario_set(tmp_path / "a", kinds, set_seed=1), MODEL, OTHER, 3)
    without = Plan.of(scenario_set(tmp_path / "b", kinds), MODEL, OTHER, 3)
    for plan in (with_seed, without):
        assert [job.scenario for job in plan.comparison_jobs()] == ["p-1", "p-2"]
    assert without.compared is None


def test_one_run_is_one_process_of_the_run_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Script then agent: the script, and the model behind it; what it prints goes to a
    file next to its folder."""
    seen: dict[str, Any] = {}

    def fake_run(command: list[str], **kwargs: Any) -> None:
        seen.update(command=command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)
    job = Job(HYBRID, MODEL, "s-1", tmp_path / "s-1.yaml", 2)
    folder = job.folder(tmp_path / "out")
    output = folder.with_name("rep-2.out")
    folder.parent.mkdir(parents=True)
    launch(job, folder, output, Options(thresholds="demo", virtual_seconds=600))

    command = seen["command"]
    assert command[1:3] == ["-m", "ocpp_ops.eval.run"]
    after = dict(zip(command[3::2], command[4::2], strict=False))
    assert after["--scenario"] == str(tmp_path / "s-1.yaml")
    assert after["--approver"] == "simulated"  # "everything" for the injection suite
    assert after["--out"] == str(tmp_path / "out" / HYBRID / MODEL / "s-1" / "rep-2")
    assert (after["--thresholds"], after["--virtual-seconds"]) == ("demo", "600")
    assert "--script" in command and command[-2:] == ["--model", MODEL]
    assert seen["stdout"].name == str(output) and seen["check"] is False


def test_only_some_scenarios_of_a_set(tmp_path: Path) -> None:
    """A pilot: the plan keeps the scenarios named, with their problems, and refuses a
    name the set does not have."""
    folder = scenario_set(tmp_path / "set", KINDS)
    plan = Plan.of(folder, MODEL, None, repetitions=1, only=["s-4", "s-1"])
    assert [name for name, _, _ in plan.scenarios] == ["s-1", "s-4"]
    assert plan.problems == {"s-1": ["A1"], "s-4": ["A1"]}
    with pytest.raises(ValueError, match="no scenario s-9 in"):
        Plan.of(folder, MODEL, None, repetitions=1, only=["s-1", "s-9"])


def test_the_command_runs_a_subset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = scenario_set(tmp_path / "set", KINDS)
    seen: list[Plan] = []

    def fake_campaign(plan: Plan, out: Path, **options: Any) -> dict[str, Any]:
        seen.append(plan)
        return {"runs": [], "cost_usd": 0.0, "stopped": None}

    monkeypatch.setattr(campaign, "run_campaign", fake_campaign)
    campaign.main(["--set", str(folder), "--out", str(tmp_path / "out"), "--only", "s-2, s-3"])
    assert [name for name, _, _ in seen[0].scenarios] == ["s-2", "s-3"]
    with pytest.raises(SystemExit, match="no scenario s-9"):
        campaign.main(["--set", str(folder), "--out", str(tmp_path / "out"), "--only", "s-9"])
