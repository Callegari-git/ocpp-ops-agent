"""What the test campaign could show, from the spread of a development campaign.

  python -m ocpp_ops.eval.power runs/dev-haiku

For each pre-registered hypothesis tested on an interval: the spread of the per-scenario
values seen in the development campaign, and what it gives at the test set's sizes
(eval/generator.py TEST, eval/campaign.py COMPARED). The expected half-width of the 95%
interval is 1.96 standard errors; the smallest effect found 80% of the time is
1.96 + 0.84 = 2.80 standard errors (the normal approximation of the bootstrap, with the
standard error sd / sqrt(n), n the number of scenarios).

Where the development campaign has no spread to measure (no held-out type in it, no run
of the model to compare with, or every run good), the largest spread a share can have is
used (sd 0.5 per scenario, 0.71 for a difference of two independent shares) and said
so, next to the spread of the whole development campaign as a lower guess. The other
hypotheses are compared without an interval: their line says what moves the verdict.

Written for the hypotheses of ROADMAP.md, before the freeze: what the test could have
shown, whatever it shows.
"""

import argparse
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean, stdev

from ocpp_ops.eval.campaign import AGENT, COMPARED, HYBRID, SCRIPT
from ocpp_ops.eval.generator import TEST
from ocpp_ops.eval.hypotheses import MARGIN, SINGLE
from ocpp_ops.eval.tally import (
    Campaign,
    incidents_of,
    load,
    runs_of,
    shares_of,
    table,
    values,
)

Z95, Z80 = 1.96, 0.84
WORST = 0.5  # the largest standard deviation of a share between 0 and 1
HELD_OUT_SCENARIOS = TEST.held_out


@dataclass(frozen=True)
class Detectable:
    """What n scenarios with this spread can tell."""

    n: int
    sd: float
    source: str  # where the spread comes from

    @property
    def half_width(self) -> float:
        return Z95 * self.sd / math.sqrt(self.n)

    @property
    def smallest(self) -> float:
        """The smallest effect found 80% of the time, two-sided at 5%."""
        return (Z95 + Z80) * self.sd / math.sqrt(self.n)


def spread(per_scenario: Mapping[str, float]) -> float | None:
    """The standard deviation of per-scenario values; None: nothing to measure (fewer
    than two, or all the same)."""
    numbers = list(per_scenario.values())
    if len(numbers) < 2 or stdev(numbers) == 0:
        return None
    return stdev(numbers)


def _gap(ours: Mapping[str, float], theirs: Mapping[str, float]) -> dict[str, float]:
    return {name: ours[name] - theirs[name] for name in ours.keys() & theirs.keys()}


def _measured(sd: float | None, n: int, what: str, fallback: float) -> Detectable:
    if sd is None:
        return Detectable(n, fallback, f"no spread in the dev runs on {what}: largest possible")
    return Detectable(n, sd, f"dev runs, {what}")


def _pts(share: float) -> str:
    return f"{100 * share:.1f} pts"


def _row(name: str, one: Detectable, found: str) -> list[str]:
    return [name, str(one.n), f"{one.sd:.2f} ({one.source})", f"±{_pts(one.half_width)}", found]


def _not_beating(one: Detectable, who: str) -> str:
    """Non-superiority with the margin: supported (upper bound below it) and not
    supported (lower bound above 0), each 80% of the time, for which true differences."""
    limit = MARGIN - one.smallest
    if limit >= 0:
        supported = f"supported if {who} is not ahead by more than {_pts(limit)}"
    else:
        supported = f"supported only if {who} is behind by {_pts(-limit)} or more"
    return f"{supported}; not supported if {who} is ahead by {_pts(one.smallest)} or more"


def _more_than_half(one: Detectable) -> str:
    high, low = 0.5 + one.smallest, 0.5 - one.smallest
    return (
        f"supported if each arm's true share is {100 * high:.0f}% or more; "
        f"not supported if one is {100 * low:.0f}% or less"
    )


def lines(campaign: Campaign) -> list[str]:
    model = campaign.model
    script = shares_of(campaign, SCRIPT, None)
    agent, hybrid = shares_of(campaign, AGENT, model), shares_of(campaign, HYBRID, model)
    single = _gap(
        shares_of(campaign, AGENT, model, SINGLE), shares_of(campaign, SCRIPT, None, SINGLE)
    )
    h1 = _measured(spread(single), TEST.single, "single problems, agent - script", WORST)
    h2 = _measured(spread(_gap(hybrid, script)), TEST.total, "all, hybrid - script", WORST)
    whole = spread(agent)
    h3 = Detectable(HELD_OUT_SCENARIOS, WORST, "no held-out type in the dev set: largest possible")
    h7 = Detectable(COMPARED, math.sqrt(2) * WORST, "no run of the other model: largest possible")
    rows = [
        _row("H1", h1, _not_beating(h1, "the agent")),
        _row("H2", h2, f"a gain of {_pts(h2.smallest)} or more"),
        _row("H3", h3, _more_than_half(h3)),
        _row("H7", h7, _not_beating(h7, "the other model")),
    ]
    if whole is not None:  # a lower guess, where nothing better was measured
        source = "spread of the agent's dev runs, all kinds: a lower guess"
        h3_low = Detectable(HELD_OUT_SCENARIOS, whole, source)
        h7_low = Detectable(COMPARED, math.sqrt(2) * whole, source)
        rows.append(_row("H3", h3_low, _more_than_half(h3_low)))
        rows.append(_row("H7", h7_low, _not_beating(h7_low, "the other model")))
    incidents = fmean(values(runs_of(campaign, AGENT, model), incidents_of).values() or [0.0])
    expected = incidents * TEST.total
    header = ["Hypothesis", "Scenarios", "Spread per scenario (sd)", "95% interval",
              "Found 80% of the time"]  # fmt: skip
    return [
        "# What the test campaign could show",
        "",
        f"From {campaign.folder}: the spread of its per-scenario values, at the test set's "
        f"sizes ({TEST.total} scenarios: {TEST.single} single, {TEST.look_alike} look-alike, "
        f"{TEST.pair} pairs, {TEST.held_out} held-out; {COMPARED} for the other model). "
        "Normal approximation: interval 1.96 standard errors, effect found 80% of the time "
        "2.80, the standard error being sd / sqrt(scenarios).",
        "",
        *table(header, rows),
        f"- H4: no interval. About {expected:.0f} incidents per arm ({incidents:.2f} per "
        f"scenario in the dev runs of the agent alone); under 2% means fewer than "
        f"{0.02 * expected:.1f} wrong actions per arm, and with none the one-sided 95% upper "
        f"bound on the rate is {3 / expected:.1%} (3 / incidents).",
        "- H5: hand scores of about 30 escalations (6 of the script's): one script item moves "
        "its share by 17 points; only a large gap can show.",
        "- H6: no interval; a comparison of two costs per incident.",
        "",
    ]


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m ocpp_ops.eval.power",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("folder", type=Path, help="a development campaign's folder")
    args = parser.parse_args(argv)
    if not args.folder.is_dir():
        sys.exit(f"python -m ocpp_ops.eval.power: no folder {args.folder}")
    print("\n".join(lines(load(args.folder))))


if __name__ == "__main__":
    main()
