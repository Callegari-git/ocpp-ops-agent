"""A campaign in real time (eval/pace.py): wall time per run, and the pace of model
requests across the runs that ran in parallel, read from the transcripts."""

import gzip
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from campaign_helpers import FakeLaunch, scenario_set
from ocpp_ops.eval.campaign import Job, Plan, run_campaign
from ocpp_ops.eval.pace import peak, per_minute, sent_times
from ocpp_ops.eval.results import write
from ocpp_ops.eval.tally import load

START = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)


def _at(*seconds: float) -> list[datetime]:
    return [START + timedelta(seconds=s) for s in seconds]


def test_the_peak_is_the_most_requests_within_one_minute() -> None:
    assert peak([]) == 0 and peak(_at(0)) == 1
    # A window holds less than a minute: 10 and 70 are not in one. At most 4 (50 to 70).
    assert peak(_at(0, 10, 50, 61, 65, 70)) == 4
    assert peak(_at(0, 60, 120)) == 1  # exactly a minute apart: never in the same one
    assert per_minute(_at(0, 30, 60, 90, 120)) == 2.5  # 5 in 2 minutes
    assert per_minute(_at(0)) is None and per_minute(_at(5, 5)) is None


def _transcript(seconds: list[float]) -> Callable[[Path], None]:
    """A transcript with a request leaving at each of these seconds (and a line written
    before sent_at_wall existed, which is skipped)."""

    def write_it(folder: Path) -> None:
        lines = [{"kind": "run", "model": "m"}, {"kind": "request", "latency_s": 1.0}]
        lines += [{"kind": "request", "sent_at_wall": at.isoformat()} for at in _at(*seconds)]
        with gzip.open(folder / "transcript.jsonl.gz", "wt", encoding="utf-8") as out:
            out.writelines(json.dumps(line) + "\n" for line in lines)

    return write_it


def test_a_campaign_s_pace_is_in_its_results(tmp_path: Path) -> None:
    """Two runs of the agent in parallel, whose requests interleave; the script's runs
    have no transcript and take 60 s; the hybrid runs are copies of them, not counted."""
    plan = Plan.of(scenario_set(tmp_path / "set", {"s-1": "single", "s-2": "single"}),
                   "claude-haiku-5-5", None, repetitions=1)  # fmt: skip

    def decide(job: Job, attempt: int) -> dict[str, Any]:
        if job.model is None:
            return {"wall_seconds": 60.0}
        offset = 0.0 if job.scenario == "s-1" else 5.0
        return {"wall_seconds": 90.0 + offset,
                "files": _transcript([offset + 10 * n for n in range(6)])}  # fmt: skip

    out = tmp_path / "out"
    run_campaign(plan, out, run_it=FakeLaunch(decide), say=lambda line: None)
    times = sent_times(load(out))
    assert len(times) == 12 and times == sorted(times)

    printed = write(out)
    real = printed[printed.index("## In real time") :]
    assert "| script alone | 2 | 60 s | 60 s |" in real
    assert "| agent alone (claude-haiku-5-5) | 2 | 92 s | 95 s |" in real
    assert "| script then agent (claude-haiku-5-5) | 0 | n/a | n/a |" in real  # copies
    # 0..50 and 5..55: all 12 within 55 s; 12 over 55 s is 13.1 per minute.
    assert "Model requests: 12; at most 12 in one minute; 13.1 per minute on average" in real
