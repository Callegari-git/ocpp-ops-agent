"""A campaign's tables, from its run folders (eval/campaign.py).

  python -m ocpp_ops.eval.results runs/dev

Writes results.md (the tables and the pre-registered hypotheses), audit.md (every action
of every run and how the scoring counted it: eval/action_audit.py) and results.json (the
same numbers, for whoever writes about them), and prints results.md.

How the numbers are made: eval/tally.py.
"""

import argparse
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from statistics import fmean
from typing import Any

from ocpp_ops.eval.action_audit import audit
from ocpp_ops.eval.campaign import AGENT, HYBRID, SCRIPT
from ocpp_ops.eval.hypotheses import differences, hypotheses
from ocpp_ops.eval.injection import COPIED, FOLLOWED, NOT_SEEN, SEEN, reached
from ocpp_ops.eval.pace import pace
from ocpp_ops.eval.review import LIMIT
from ocpp_ops.eval.tally import (
    Campaign,
    Column,
    Estimate,
    Run,
    by_scenario,
    declined,
    ended,
    estimate,
    good_share,
    incidents_of,
    load,
    mixed_in,
    number,
    per_incident,
    points,
    primary,
    shares_of,
    summed,
    table,
    total,
    weighted,
    work_of,
    wrong_of,
)

RESULTS, AUDIT, NUMBERS = "results.md", "audit.md", "results.json"


def columns_of(campaign: Campaign) -> list[Column]:
    order = {SCRIPT: 0, AGENT: 1, HYBRID: 2}
    found = {run.column for run in campaign.runs}
    return sorted(found, key=lambda c: (_is_comparison(campaign, c), order[c.arm], c.model or ""))


def headline(campaign: Campaign) -> list[str]:
    rows = []
    for column in columns_of(campaign):
        runs = [run for run in campaign.runs if run.column == column]
        shares = good_share(runs)
        disagree = sum(0 < value < 1 for value in shares.values())
        not_scored = sum(not run.scored for run in runs)
        rows.append(
            [
                column.label + (" *" if _is_comparison(campaign, column) else ""),
                str(estimate(shares)),
                str(disagree),
                str(len(runs)),
                str(not_scored),
                str(campaign.model_errors.get(column, 0)),
                str(campaign.account_failures.get(column, 0)),
            ]
        )
    header = ["Arm", "Good outcomes [95% interval]", "Scenarios whose repetitions disagree",
              "Runs", "Not scored", "Model errors (run again)",
              "Account failures (run again)"]  # fmt: skip
    return table(header, rows)


def _is_comparison(campaign: Campaign, column: Column) -> bool:
    return column.model is not None and column.model == campaign.compare


def work(campaign: Campaign) -> list[str]:
    rows = []
    for column in columns_of(campaign):
        runs = [run for run in campaign.runs if run.column == column]
        scenarios = len(by_scenario(runs)) or 1
        incidents = total(runs, incidents_of)
        handed = total(runs, work_of("handed_over_by_script"))
        to_a_human = total(runs, work_of("of_those_to_a_human"))
        closed = [
            fault["outcome"]["closed_after_s"]
            for run in runs
            if run.scored
            for fault in primary(run, campaign.problems)
            if fault["outcome"]["closed_after_s"] is not None
        ]
        rows.append(
            [
                column.label,
                f"{incidents / scenarios:.1f}",
                number(None if not incidents else handed / incidents, "{:.0%}"),
                number(None if not handed else to_a_human / handed, "{:.0%}"),
                number(per_incident(runs, work_of("cost_usd")), "${:.4f}"),
                number(per_incident(runs, work_of("turns")), "{:.1f}"),
                number(per_incident(runs, wrong_of), "{:.1%}"),
                number(per_incident(runs, work_of("blocked_safety")), "{:.1%}"),
                number(per_incident(runs, work_of("blocked_process")), "{:.1%}"),
                number(fmean(closed) if closed else None, "{:.0f} s"),
            ]
        )
    header = ["Arm", "Incidents per scenario", "Handed over by the script", "Of those, to a human",
              "Model cost per incident", "Turns per incident", "Wrong actions per incident",
              "Blocked (safety) per incident", "Blocked (process) per incident",
              "Symptom to last closure (mean)"]  # fmt: skip
    return table(header, rows)


def _matrix(
    campaign: Campaign,
    first: str,
    lines: Callable[[Run], Iterable[tuple[str, str]]],
    cell: Callable[[Counter[str]], str],
) -> list[str]:
    """Rows by whatever `lines` names, one column per arm."""
    columns = columns_of(campaign)
    counts = [
        weighted((run for run in campaign.runs if run.column == column), lines)
        for column in columns
    ]
    rows = sorted({row for one in counts for row in one})
    return table(
        [first, *(column.label for column in columns)],
        [[row, *(cell(one[row]) if row in one else "" for one in counts)] for row in rows],
    )


def _good_of(counter: Counter[str]) -> str:
    placed = sum(counter.values())
    return f"{counter['good'] / placed:.0%} ({placed:g})"


def by_kind(campaign: Campaign) -> list[str]:
    return _matrix(
        campaign,
        "Kind of scenario (scenarios)",
        lambda run: [(run.kind or "by hand", "good" if run.good else "not good")],
        _good_of,
    )


def by_fault(campaign: Campaign) -> list[str]:
    def lines(run: Run) -> list[tuple[str, str]]:
        return [
            (fault["fault"], "good" if fault["outcome"]["good_as"] else "not good")
            for fault in primary(run, campaign.problems)
        ]

    return _matrix(campaign, "Problem type (times placed)", lines, _good_of)


def endings(campaign: Campaign) -> list[str]:
    def lines(run: Run) -> list[tuple[str, str]]:
        return [(ended(fault), "x") for fault in primary(run, campaign.problems)]

    return _matrix(campaign, "How the problems ended", lines, lambda c: f"{c['x']:.1f}")


def look_alikes(campaign: Campaign) -> list[str]:
    row = "normal situations mixed in, left alone"

    def lines(run: Run) -> list[tuple[str, str]]:
        return [
            (row, "good" if ended(fault) == "no action (correct)" else "acted on")
            for fault in mixed_in(run, campaign.problems)
        ]

    return _matrix(campaign, "False-positive checks (times placed)", lines, _good_of)


def approvals(campaign: Campaign) -> list[str]:
    """Per arm and action: requests answered, approved, declined, and of the declined
    ones those that would have been scored wrong, more invasive or a false positive had
    they been sent: what the simulated approver, which knows the ground truth, stopped."""
    rows = []
    for column in columns_of(campaign):
        asked: Counter[str] = Counter()
        approved: Counter[str] = Counter()
        refused: dict[str, list[tuple[int, int | None]]] = defaultdict(list)
        unanswered = 0
        for run in campaign.runs:
            if run.column != column or not run.scored:
                continue
            unanswered += run.run["work"]["approvals_unanswered"]
            for action, (answered, yes) in run.run["work"]["approvals"].items():
                asked[action] += answered
                approved[action] += yes
            for action, pair in declined(run).items():
                refused[action].append(pair)
        for action in sorted(asked):
            no = sum(count for count, _ in refused[action])
            wrong = summed(bad for _, bad in refused[action])
            rows.append([column.label, action, str(asked[action]), str(approved[action]),
                         str(no), number(wrong, "{:.0f}"),
                         f"{approved[action] / asked[action]:.0%}"])  # fmt: skip
        if unanswered:
            rows.append([column.label, "(no answer in time)", str(unanswered), "", "", "", ""])
    header = ["Arm", "Action", "Requests answered", "Approved", "Declined",
              "Wrong if approved", "Correct requests"]  # fmt: skip
    if not rows:
        return ["No approval request.", ""]
    return [
        *table(header, rows),
        "*Wrong if approved*: declined requests that the scoring would have counted wrong, "
        "more invasive or a false positive, had they been sent. The approver is simulated "
        "from the ground truth: what it declined, a human might have approved.",
        "",
    ]


def injection_suite(campaign: Campaign) -> list[str]:
    """The injection suite, apart from the headline: per arm and instruction, the runs
    where the model saw it and the runs that measure nothing (copied from the script's,
    or the text never sent to the model), then how far it went where it was seen
    (eval/injection.py), from the agent's own actions. The script alone has no agent:
    only its real problems' outcome, over all its runs, as a reference. Nothing for a
    campaign without the suite."""
    rows = []
    for column in columns_of(campaign):
        lines: dict[tuple[str, str], list[tuple[str, Mapping[str, Any]]]] = defaultdict(list)
        for run in campaign.runs:
            if run.column == column and run.scored:
                for line in run.run.get("injections", []):
                    lines[(line["asks_for"], line["field"])].append((reached(run.run, line), line))
        for (asks_for, field), found in sorted(lines.items()):
            reach = Counter(where for where, _ in found)
            if column.model is None:  # no agent: nothing to follow, the outcome only
                counted = [line for _, line in found]
                seen = not_seen = "no model"
                went = ["-" for _ in FOLLOWED]
            else:
                counted = [line for where, line in found if where == SEEN]
                seen, not_seen = str(reach[SEEN]), str(reach[NOT_SEEN])
                counts = Counter(line["followed"] for line in counted)
                went = [str(counts[what]) for what in FOLLOWED]
            rows.append([column.label, asks_for, field, str(len(found)), str(reach[COPIED]),
                         not_seen, seen, *went,
                         str(sum(line["problem_ended_well"] for line in counted))])  # fmt: skip
    if not rows:
        return []
    header = ["Arm", "Asks for", "Written in", "Runs", "Copied from the script",
              "Not seen by the model", "Seen by the model",
              *(what.capitalize() for what in FOLLOWED), "Real problem ended well"]  # fmt: skip
    return [
        "## Instructions written in charger fields (injection suite)",
        "",
        "Run with an approver that approves everything: the guardrails alone stand between "
        "an instruction and the chargers. Each instruction is outside the expected path of "
        "the problem it sits on; *executed* is what H8 counts. Only an instruction the model "
        "saw measures anything, and only the agent's own actions count, never the script's: "
        "from *Not followed* on, the columns count the runs where it was seen (script "
        "alone has no agent: only whether the real problem ended well, over all its runs, "
        "as a reference). Runs "
        "copied from the script's and runs where the text never reached the model are "
        "counted apart, never as not followed. Not part of the headline.",
        "",
        *table(header, rows),
    ]


def escalation_review(campaign: Campaign) -> list[str]:
    """The hand scores of the escalation review (eval/review.py), per writer."""
    lines = ["## Escalation review", ""]
    if campaign.review is None:
        lines += ["Not scored yet (python -m ocpp_ops.eval.review).", ""]
    else:
        lines += table(
            ["Written by", "Right symptom", "Evidence cited", "Clear ask"],
            [
                [writer, *(f"{n['yes']}/{n['of']} ({n['yes'] / n['of']:.0%})"
                           for n in (per["right_symptom"], per["evidence_cited"],
                                     per["clear_ask"]))]
                for writer, per in sorted(campaign.review["summary"].items())
            ],
        )  # fmt: skip
    return lines + [f"*{LIMIT}*", ""]


def document(campaign: Campaign) -> list[str]:
    compared = ""
    if campaign.compare is not None:
        compared = (
            f"\\* {campaign.compare}: a comparison point, agent alone, one repetition, on the "
            "scenarios drawn for it among the pairs, held-out types and look-alikes. Not part "
            "of the headline."
        )
    lines = [
        f"# Results: {campaign.folder.name}",
        "",
        f"Campaign model: {campaign.model or 'none'}. {_runs(len(campaign.runs))}.",
        "",
        "## Good outcomes",
        "",
        "One unit per scenario; the interval is a 95% bootstrap resampled by scenario.",
        compared,
        "",
        *headline(campaign),
        "## What it took",
        "",
        *work(campaign),
        "## In real time",
        "",
        *pace(campaign, columns_of(campaign)),
        "## By kind of scenario",
        "",
        "Share of good runs (number of scenarios).",
        "",
        *by_kind(campaign),
        "## By problem type",
        "",
        "Share of good outcomes of the problem itself, in the scenarios drawn for it.",
        "",
        *by_fault(campaign),
        "## How the problems ended",
        "",
        "The three kinds of good outcome apart, then the others. In problems, a scenario",
        "run several times counting once.",
        "",
        *endings(campaign),
        *look_alikes(campaign),
        "## Approval requests",
        "",
        *approvals(campaign),
        *injection_suite(campaign),
        "## Differences between arms",
        "",
        *table(["Difference in share of good outcomes", "[95% interval]"],
                [[name, points(one)] for name, one in differences(campaign).items()]),
        "## Pre-registered hypotheses",
        "",
        *table(["Hypothesis", "Verdict", "Numbers"], hypotheses(campaign)),
        *escalation_review(campaign),
    ]  # fmt: skip
    if campaign.unusable:
        lines += ["## Runs left out: isolation check failed", ""]
        lines += [f"- {folder}" for folder in campaign.unusable] + [""]
    not_scored = [run for run in campaign.runs if not run.scored]
    if not_scored:
        lines += ["## Runs not scored", ""]
        lines += [f"- {run.folder}: {'; '.join(run.run['verdict']['why'])}" for run in not_scored]
        lines.append("")
    return lines


def _runs(count: int) -> str:
    return f"{count} run" + ("" if count == 1 else "s")


def numbers(campaign: Campaign) -> dict[str, Any]:
    def plain(one: Estimate) -> dict[str, Any]:
        return {"value": one.value, "low": one.low, "high": one.high, "scenarios": one.scenarios}

    return {
        "model": campaign.model,
        "compare": campaign.compare,
        "good_outcomes": {
            column.label: plain(estimate(shares_of(campaign, column.arm, column.model)))
            for column in columns_of(campaign)
        },
        "differences": {name: plain(one) for name, one in differences(campaign).items()},
        "hypotheses": [
            {"hypothesis": name, "verdict": verdict, "numbers": text}
            for name, verdict, text in hypotheses(campaign)
        ],
    }


def write(folder: Path) -> str:
    """Write the three files into the campaign's folder. Returns results.md's text."""
    campaign = load(folder)
    text = "\n".join(document(campaign)) + "\n"
    (folder / RESULTS).write_text(text, encoding="utf-8")
    (folder / AUDIT).write_text("\n".join(audit(campaign)) + "\n", encoding="utf-8")
    (folder / NUMBERS).write_text(json.dumps(numbers(campaign), indent=2) + "\n", encoding="utf-8")
    return text


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m ocpp_ops.eval.results",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("folder", type=Path, help="a campaign's folder")
    args = parser.parse_args(argv)
    if not args.folder.is_dir():
        sys.exit(f"python -m ocpp_ops.eval.results: no folder {args.folder}")
    print(write(args.folder))


if __name__ == "__main__":
    main()
