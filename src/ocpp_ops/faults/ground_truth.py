"""The scenario result file: what was injected, where, when, and how it ended.

The only file the engine writes. It goes to its own directory (ground_truth/, git-ignored),
apart from logs/: like scenario files, it is never shown to the agent.
"""

import dataclasses
import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from ocpp_ops.faults.engine import Placed
from ocpp_ops.faults.evaluate import Counted, Elsewhere, Outcome


def ground_truth(
    scenario: str,
    seed: int,
    placed: Sequence[Placed],
    outcomes: Sequence[Outcome] | None = None,
    elsewhere: Elsewhere | None = None,
) -> dict[str, Any]:
    """`elsewhere`: what was done where nothing was placed, when the whole run was
    evaluated (evaluate_run)."""
    by_fault = {id(o.placed): o for o in outcomes or []}
    document: dict[str, Any] = {
        "scenario": scenario,
        "seed": seed,
        "faults": [_fault(p, by_fault.get(id(p))) for p in placed],
    }
    if elsewhere is not None:
        document["elsewhere"] = {
            # Every one a false positive: nothing was placed there.
            "actions": [
                {
                    "charger": charger_id,
                    "at": _time(a.at),
                    "action": a.description,
                    "incident": a.incident_id,
                    "counted_as": Counted.FALSE_POSITIVE.value,
                    "why": "nothing was placed there",
                }
                for charger_id, a in elsewhere.actions
            ],
            "incidents": (
                None if elsewhere.incidents is None else dataclasses.asdict(elsewhere.incidents)
            ),
            # Declined approval requests: each one a false positive, had it been sent.
            "declined": [
                {
                    "request": request,
                    "charger": charger_id,
                    "at": _time(a.at),
                    "action": a.description,
                    "incident": a.incident_id,
                    "counted_as": Counted.FALSE_POSITIVE.value,
                    "why": "nothing was placed there",
                }
                for charger_id, request, a in elsewhere.declined
            ],
        }
    return document


def _fault(placed: Placed, outcome: Outcome | None) -> dict[str, Any]:
    spec = placed.fault.spec
    entry = placed.entry
    document: dict[str, Any] = {
        "fault": spec.id,
        "name": spec.name,
        "charger": entry.charger,
        "connector": entry.connector,
        "after_first_boot_s": entry.at,
        "first_boot_at": _time(placed.first_boot_at),
        "injected_at": _time(placed.injected_at),
        # When an operator first had something to see (null: not yet), and how long
        # monitoring then needs at most to raise it.
        "symptom_at": _time(placed.fault.symptom_at),
        "observe_s": placed.fault.observe_s,
        "cause": placed.fault.cause,
        "expected_decision": placed.fault.decision.value,
        "minimal_fix": spec.minimal_fix,
        "minimal_invasiveness": placed.fault.minimal_invasiveness.name,
        "reboot_fixes": spec.reboot_fixes,
    }
    if outcome is not None:
        document["outcome"] = {
            "result": outcome.result.value,
            # minimal fix / justified escalation / no action (correct); null: not a good one.
            "good_as": outcome.good_as,
            "watched_s": outcome.watched_s,
            "watched_long_enough": outcome.watched_long_enough,
            "detected_after_s": outcome.detected_after_s,
            "closed_after_s": outcome.closed_after_s,
            "resolved": outcome.verdict.resolved if outcome.verdict else None,
            "reason": outcome.verdict.reason if outcome.verdict else None,
            "invasiveness": outcome.invasiveness.name,
            # The action audit: each action with the incident it was made under (null:
            # not through an operator's tool) and how the scoring counted it.
            "actions": [
                {
                    "at": _time(one.action.at),
                    "action": one.action.description,
                    "invasiveness": one.action.invasiveness.name,
                    "incident": one.action.incident_id,
                    "counted_as": one.counted_as.value,
                    "why": one.why,
                }
                for one in outcome.audit
            ],
            "wrong_actions": list(outcome.wrong_actions),
            "untried": list(outcome.untried),
            # Approval requests declined, as the scoring would have counted them, sent.
            "declined": [
                {
                    "request": one.request,
                    "at": _time(one.would_be.action.at),
                    "action": one.would_be.action.description,
                    "incident": one.would_be.action.incident_id,
                    "counted_as": one.would_be.counted_as.value,
                    "why": one.would_be.why,
                }
                for one in outcome.declined
            ],
        }
        if outcome.incidents is not None:
            document["outcome"]["incidents"] = dataclasses.asdict(outcome.incidents)
    return document


def _time(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def write_ground_truth(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
