"""What the test campaign could show (eval/power.py): the normal approximation, the spread
read from a development campaign, and the largest spread where there is none to read."""

from pathlib import Path
from typing import Any

import pytest

from campaign_helpers import documents
from ocpp_ops.eval import power
from ocpp_ops.eval.campaign import AGENT, SCRIPT
from ocpp_ops.eval.power import Detectable, spread
from ocpp_ops.eval.tally import Campaign, Column, Run

MODEL = "claude-haiku-5-5"


def test_the_interval_and_the_effect_found_80_percent_of_the_time() -> None:
    one = Detectable(25, 0.5, "x")  # a standard error of 0.1
    assert one.half_width == pytest.approx(0.196)
    assert one.smallest == pytest.approx(0.28)


def test_a_spread_needs_two_different_values() -> None:
    assert spread({"a": 1.0}) is None
    assert spread({"a": 1.0, "b": 1.0}) is None
    assert spread({"a": 0.0, "b": 1.0}) == pytest.approx(0.7071, abs=1e-4)


def test_non_superiority_says_for_which_differences_it_can_be_supported() -> None:
    narrow = power._not_beating(Detectable(100, 0.1, "x"), "the agent")  # smallest 2.8 pts
    assert narrow.startswith("supported if the agent is not ahead by more than 7.2 pts;")
    wide = power._not_beating(Detectable(16, 0.5, "x"), "the agent")  # smallest 35 pts
    assert wide.startswith("supported only if the agent is behind by 25.0 pts or more;")
    assert wide.endswith("not supported if the agent is ahead by 35.0 pts or more")


def _run(arm: str, scenario: str, good: bool, rep: int = 1, **settings: Any) -> Run:
    column = Column(arm, None if arm == SCRIPT else MODEL)
    run, truth = documents(scenario, good=good, **settings)
    return Run(column, scenario, rep, f"{arm}/{scenario}/rep-{rep}", run, truth)


def test_the_lines_read_the_dev_spread_and_fall_back_to_the_largest() -> None:
    """Single problems where the script misses half and the agent none: a spread to read.
    No hybrid run, no held-out type, no other model: the largest spread, said so."""
    runs = []
    for n in range(10):
        runs += [_run(SCRIPT, f"s-{n}", n % 2 == 0), _run(AGENT, f"s-{n}", True, opened=2)]
    runs.append(_run(AGENT, "s-x", False, opened=2))
    text = "\n".join(power.lines(Campaign(Path("dev"), MODEL, None, {}, runs, [], {})))
    assert "| H1 | 80 | 0.53 (dev runs, single problems, agent - script) | ±11.5 pts |" in text
    assert "| H2 | 200 | 0.50 (no spread in the dev runs on all, hybrid - script: largest" in text
    assert "| H3 | 30 | 0.50 (no held-out type in the dev set: largest possible) |" in text
    assert "| H7 | 40 | 0.71 (no run of the other model: largest possible) |" in text
    assert "a lower guess" in text  # the agent's own runs do spread
    assert "About 400 incidents per arm (2.00 per scenario" in text


def test_the_command_needs_a_folder(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="no folder"):
        power.main([str(tmp_path / "nowhere")])
