"""Run folders as python -m ocpp_ops.eval.run leaves them, written by hand: what the
campaign runner and the tables read (run.json and result.json), and nothing else. A
real run takes 40 s; these take nothing, and say exactly what the tables must make of
them."""

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ocpp_ops.eval.campaign import Job, Options
from ocpp_ops.eval.run import RESULT, RUN


def fault(
    fault_id: str = "A1",
    good_as: str | None = "minimal fix",
    *,
    result: str | None = None,
    charger: str = "CP-001",
    connector: int | None = None,
    closed_after_s: float | None = 300.0,
    actions: Sequence[Mapping[str, Any]] = (),
    incidents: Sequence[str] = (),
    drawn: Mapping[str, str] | None = None,
    expected: str = "fix",
) -> dict[str, Any]:
    """One placed problem of result.json, with its outcome. `incidents`: the ids of the
    incidents attributed to it; `drawn`: its parameters (result.json's "cause")."""
    return {
        "fault": fault_id,
        "charger": charger,
        "connector": connector,
        "cause": dict(drawn or {}),
        "expected_decision": expected,
        "outcome": {
            "result": result or good_as or "not resolved",
            "good_as": good_as,
            "closed_after_s": closed_after_s,
            "actions": list(actions),
            "incidents": {"incidents": list(incidents)},
        },
    }


def action(
    description: str,
    counted_as: str = "good path",
    *,
    at: str = "2026-11-24T12:05:00+00:00",
    incident: str | None = "INC-0001",
    why: str = "",
) -> dict[str, Any]:
    """One line of an outcome's action audit."""
    return {
        "at": at,
        "action": description,
        "invasiveness": "TARGETED",
        "incident": incident,
        "counted_as": counted_as,
        "why": why,
    }


def documents(
    scenario: str,
    *,
    kind: str | None = "single",
    good: bool = True,
    scored: bool = True,
    why: Sequence[str] = (),
    model_errors: int = 0,
    account_failure: str | None = None,
    opened: int = 1,
    cost_usd: float = 0.0,
    turns: int = 0,
    handed_over: int = 0,
    to_a_human: int = 0,
    wrong_actions: int = 0,
    blocked_safety: Sequence[str] = (),
    blocked_process: Sequence[str] = (),
    approvals: Mapping[str, tuple[int, int]] | None = None,
    approvals_unanswered: int = 0,
    declined: Mapping[str, tuple[int, int]] | None = None,
    faults: Sequence[Mapping[str, Any]] | None = None,
    elsewhere: Sequence[Mapping[str, Any]] = (),
    isolation: Mapping[str, Any] | None = None,
    wall_seconds: float = 40.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """run.json and result.json of one run, with what the tables read. `declined`: per
    operation, (requests declined, wrong if approved); None: a run made before run.json
    recorded it. `account_failure`: the run ended on one, with this error text."""
    faults = [fault()] if faults is None else list(faults)
    truth = {"scenario": scenario, "faults": faults,
             "elsewhere": {"actions": list(elsewhere), "incidents": None}}  # fmt: skip
    run = {
        "scenario": scenario,
        "kind": kind,
        "wall_seconds": wall_seconds,
        "incidents": {
            "opened": opened,
            "open_at_the_end": 0,
            "model_errors": model_errors,
            "account_failures": int(account_failure is not None),
        },
        "account_failure": account_failure,
        "work": {
            "blocked_safety": list(blocked_safety),
            "blocked_process": list(blocked_process),
            "approvals": {name: list(pair) for name, pair in (approvals or {}).items()},
            "approvals_unanswered": approvals_unanswered,
            "turns": turns,
            "tokens": 0,
            "cost_usd": cost_usd,
            "seconds": 0.0,
            "queue_wait_s": 0.0,
            "handed_over_by_script": handed_over,
            "of_those_to_a_human": to_a_human,
            "to_a_human": to_a_human,
        },
        "verdict": {"scored": scored, "good": good and scored, "why": list(why)},
        "wrong_actions": wrong_actions,
        "actions_elsewhere": len(elsewhere),
        "isolation": isolation,
    }
    if declined is not None:
        run["declined"] = {name: list(pair) for name, pair in declined.items()}
    return run, truth


def write_run(
    folder: Path, *, files: Callable[[Path], None] | None = None, **settings: Any
) -> None:
    """A finished run's folder (<scenario>/rep-<n>/): documents() written down, and
    whatever else `files` writes into it (an incident log, a transcript)."""
    folder.mkdir(parents=True, exist_ok=True)
    run, truth = documents(folder.parent.name, **settings)
    (folder / RESULT).write_text(json.dumps(truth), encoding="utf-8")
    (folder / RUN).write_text(json.dumps(run), encoding="utf-8")
    if files is not None:
        files(folder)


# How a fake run of a job ends: write_run's settings, or None for a run that was cut
# (its folder, and no run.json). The second argument counts the attempts at this job.
Decide = Callable[[Job, int], Mapping[str, Any] | None]


class FakeLaunch:
    """Stands for one process of python -m ocpp_ops.eval.run."""

    def __init__(self, decide: Decide | None = None) -> None:
        self.decide: Decide = decide or (lambda job, attempt: {})
        self.calls: list[Job] = []

    def __call__(self, job: Job, folder: Path, output: Path, options: Options) -> None:
        attempt = sum(one == job for one in self.calls) + 1
        self.calls.append(job)
        output.write_text("what the run printed\n", encoding="utf-8")
        settings = self.decide(job, attempt)
        if settings is None:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "csms.jsonl").write_text("{}\n", encoding="utf-8")  # cut halfway
            return
        write_run(folder, **settings)


def scenario_set(
    folder: Path, kinds: Mapping[str, str | None], set_seed: int | None = None
) -> Path:
    """A folder of scenario files (only what the runner reads: name and kind), with a
    manifest naming one problem drawn for each (and the set's seed, if given)."""
    folder.mkdir(parents=True, exist_ok=True)
    listed = []
    for name, kind in kinds.items():
        lines = [f"name: {name}"] + ([f"kind: {kind}"] if kind else [])
        (folder / f"{name}.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
        listed.append({"name": name, "kind": kind, "problems": ["A1"]})
    manifest: dict[str, Any] = {"scenarios": listed}
    if set_seed is not None:
        manifest["set_seed"] = set_seed
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return folder
