"""The action audit of a campaign: every action of every run, with the incident it was
made under, the problem it was given to and how the scoring counted it (the result files
have it: faults/evaluate.py, audit()); and one table across runs, by problem type, action
and classification, with an example run for each row.

For a person to read: the scoring has many rules, and each can be wrong in a way no unit
test shows. Reviewed on the development runs before the freeze, and on the test runs.
"""

import re
from collections import defaultdict
from typing import Any

from ocpp_ops.eval.tally import Campaign, Run, table

NOTHING_PLACED = "(nothing placed)"
GOOD_PATH = "good path"


def _ended(outcome: dict[str, Any]) -> str:
    """How a problem that did not end well ended: "the problem ended not resolved:
    escalated as connector hardware failure, expected intermittent connector failure"."""
    reason = outcome.get("reason")
    return f"the problem ended {outcome['result']}" + (f": {reason}" if reason else "")


def _family(description: str) -> str:
    """An action without what differs from run to run: no connector or transaction
    number, no configuration value."""
    text = re.sub(r" connector \d+", "", description)
    text = re.sub(r" of transaction -?\d+", "", text)
    return re.sub(r"=.*$", "", text)


def audited(run: Run) -> list[dict[str, Any]]:
    """Every action of a run: its problem (or nothing placed), its incident, how it
    counted. An action given to two problems of a charger appears for each.

    "Good path" says the action was within what the expected path allows, not that the
    problem ended well: on a problem that did not, the line says how it ended and why,
    so that it never reads as approval of a failed outcome."""
    lines = []
    for fault in run.truth["faults"]:
        where = fault["charger"] + (f"/{fault['connector']}" if fault["connector"] else "")
        problem = f"{fault['fault']} on {where}"
        outcome = fault.get("outcome", {})
        for action in outcome.get("actions", []):
            line = {**action, "fault": fault["fault"], "problem": problem}
            if action["counted_as"] == GOOD_PATH and outcome.get("good_as") is None:
                line["why"] = "; ".join(filter(None, [action["why"], _ended(outcome)]))
                line["group"] = f"{GOOD_PATH}, problem not ended well"
            lines.append(line)
    for action in run.truth.get("elsewhere", {}).get("actions", []):
        on = f"{NOTHING_PLACED} {action['charger']}"
        lines.append({**action, "fault": NOTHING_PLACED, "problem": on})
    return sorted(lines, key=lambda line: line["at"])


def audit(campaign: Campaign) -> list[str]:
    grouped: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    per_run = []
    for run in campaign.runs:
        verdict = "good" if run.good else "not good" if run.scored else "not scored"
        per_run += [f"### {run.folder}: {verdict}", ""]
        per_run += [f"- {why}" for why in run.run["verdict"]["why"]]
        actions = audited(run)
        for line in actions:
            counted = line.get("group", line["counted_as"])
            grouped[(line["fault"], _family(line["action"]), counted)].append(run.folder)
        if not actions:
            per_run += ["No action.", ""]
            continue
        per_run += [""] + table(
            ["At", "Action", "Incident", "Given to", "Counted as", "Why"],
            [[line["at"], line["action"], line["incident"] or "-", line["problem"],
              line["counted_as"], line["why"]] for line in actions],
        )  # fmt: skip
    across = table(
        ["Problem type", "Action", "Counted as", "Times", "An example"],
        [[fault, action, counted, str(len(folders)), folders[0]]
         for (fault, action, counted), folders in sorted(grouped.items())],
    )  # fmt: skip
    return [
        "# Action audit",
        "",
        "Every action of every run, as the scoring counted it. *Good path*: within what the",
        "expected path allows, so not counted against the outcome (it says nothing about",
        "whether the action helped: the outcome does, and on a problem that did not end",
        "well the line says how it ended). *More invasive*: beyond the expected",
        "path's most invasive step. *Wrong*: harmful or forbidden. *False positive*: on a",
        "normal situation, or where nothing was placed.",
        "",
        "## Across runs",
        "",
        *across,
        "## Run by run",
        "",
        *per_run,
    ]
