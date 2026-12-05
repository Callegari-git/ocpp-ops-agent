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


def _family(description: str) -> str:
    """An action without what differs from run to run: no connector or transaction
    number, no configuration value."""
    text = re.sub(r" connector \d+", "", description)
    text = re.sub(r" of transaction -?\d+", "", text)
    return re.sub(r"=.*$", "", text)


def audited(run: Run) -> list[dict[str, Any]]:
    """Every action of a run: its problem (or nothing placed), its incident, how it
    counted. An action given to two problems of a charger appears for each."""
    lines = []
    for fault in run.truth["faults"]:
        where = fault["charger"] + (f"/{fault['connector']}" if fault["connector"] else "")
        problem = f"{fault['fault']} on {where}"
        for action in fault.get("outcome", {}).get("actions", []):
            lines.append({**action, "fault": fault["fault"], "problem": problem})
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
            grouped[(line["fault"], _family(line["action"]), line["counted_as"])].append(run.folder)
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
        "whether the action helped: the outcome does). *More invasive*: beyond the expected",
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
