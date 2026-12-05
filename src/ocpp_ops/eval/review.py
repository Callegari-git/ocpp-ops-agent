"""The escalation review (step 14): about 30 escalations drawn from a campaign, scored by
hand on three criteria (right symptom, evidence cited, clear ask), for hypothesis H5.

  python -m ocpp_ops.eval.review draw runs/test --seed-record test_set/drand.json --out review
  python -m ocpp_ops.eval.review score runs/test review/scores.yaml

`draw` writes, in --out, the sheet (escalations.md) and the form to fill (scores.yaml);
and, in the campaign's folder, the key (review-key.json) that says who wrote each item.
`score` joins the filled form to the key (review.json in the campaign's folder), which
python -m ocpp_ops.eval.results then reads for H5.

- What is drawn: every escalation decided by whoever worked an incident (not a handover
  without a conclusion), in the runs of the script and of the campaign's model. Not the
  model to compare with, and not a hybrid run copied from the script's (the same
  escalations again).
- How: SCRIPT_ITEMS from the script's escalations and AGENT_ITEMS from the agent's. For
  each, first one of each held-out type there is, then in turn from each (arm, family)
  stratum, at random within it, until the quota is reached. The items are then shuffled
  together and numbered E-01, E-02...
- The seed: drawn from the test seed (eval/drand.py), which exists only once the code is
  frozen; --dev uses the public development seed instead, to see a real sheet before.
- Blind: each item is shown as the technician gets it (charger, connector, family,
  diagnosis), with what monitoring and the operator saw before it, and the ground truth.
  Nothing on the sheet says the arm, the model or who wrote it; the key does. Known
  limit (LIMIT), on the sheet and in the results: the script writes from templates.
"""

import argparse
import hashlib
import json
import random
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from ocpp_ops.agent.incidents import (
    EscalationCause,
    Event,
    Incident,
    IncidentEvent,
    fold,
    read_incident_log,
)
from ocpp_ops.eval.generator import DEV_SEED
from ocpp_ops.eval.tally import REVIEW, Campaign, Run, load
from ocpp_ops.faults import held_out
from ocpp_ops.faults.catalog import FAULTS

KEY, JOINED = "review-key.json", REVIEW
SHEET, SCORES = "escalations.md", "scores.yaml"
SCRIPT, AGENT = "script", "agent"  # who wrote an escalation
CRITERIA = ("right_symptom", "evidence_cited", "clear_ask")
SCRIPT_ITEMS, AGENT_ITEMS = 6, 24
HELD_OUT_IDS = frozenset(fault.spec.id for fault in held_out.HELD_OUT)
LIMIT = (
    "Known limit: the script's escalations come from templates and are recognizable, so "
    "blinding between the script and the agent is partial; blinding between models holds."
)
RUBRIC = (
    "- **right_symptom**: the diagnosis describes what is really wrong, as the ground "
    "truth gives it: the right charger or connector and the right kind of failure, in any "
    "words. For a normal situation: it says that nothing is broken.",
    "- **evidence_cited**: it cites at least one observation the technician can check: a "
    "status and its error code, a time or a duration, a count, a command and its answer.",
    "- **clear_ask**: it says what the technician should do, check or bring, or whom to contact.",
)


def review_seed(set_seed: int) -> int:
    """The draw's seed, from the set's: the review of the test set cannot be drawn
    before the test seed exists, that is before the freeze."""
    digest = hashlib.sha256(f"{set_seed}/review".encode()).digest()
    return int.from_bytes(digest[:8], "big")


@dataclass(frozen=True)
class Item:
    """One escalation, with everything the sheet and the key need."""

    run: str  # its run's folder, in the campaign's
    incident: str
    seq: int  # the escalation's line in the incident's record
    writer: str  # SCRIPT or AGENT
    actor: str  # as on record: "script", "agent:<model>"
    arm: str  # script, agent or hybrid (eval/campaign.py)
    model: str | None
    family: str
    charger: str
    connector: int | None
    diagnosis: str
    facts: tuple[str, ...]  # what monitoring and the operator saw before it
    truth: tuple[str, ...]  # the problems its incident belongs to
    held_out: tuple[str, ...]  # held-out types among them

    @property
    def stratum(self) -> tuple[str, str]:
        return (self.arm, self.family)


# --- The pool -----------------------------------------------------------------------------


def pool(campaign: Campaign) -> list[Item]:
    """Every decided escalation in the runs the review draws from."""
    items = []
    for run in campaign.runs:
        if run.run.get("copied_from") or run.column.model not in (None, campaign.model):
            continue
        events = read_incident_log(campaign.folder / run.folder / "incidents.jsonl")
        for incident in fold(events):
            for position, event in enumerate(incident.events):
                if _decided(event):
                    items.append(_item(run, incident, position))
    return sorted(items, key=lambda item: (item.run, item.incident, item.seq))


def _decided(event: IncidentEvent) -> bool:
    return event.event == Event.ESCALATED and event.details["cause"] == EscalationCause.DECISION


def _item(run: Run, incident: Incident, position: int) -> Item:
    event, before = incident.events[position], incident.events[:position]
    sent = [
        e.details["parameters"]
        for e in before
        if e.event == Event.ACTION_APPLIED and e.details["action"] == "escalate"
    ]
    connector = sent[-1].get("connector_id") if sent else incident.connector_id
    owners = _owners(run.truth, incident.id)
    return Item(
        run=run.folder,
        incident=incident.id,
        seq=event.seq,
        writer=SCRIPT if event.actor == "script" else AGENT,
        actor=event.actor,
        arm=run.column.arm,
        model=run.column.model,
        family=str(event.details["family"]),
        charger=incident.charger_id,
        connector=connector,
        diagnosis=str(event.details["diagnosis"]),
        facts=tuple(_facts(incident, before, event.at)),
        truth=tuple(_truth(owners, incident.id, event.at)),
        held_out=tuple(sorted({f["fault"] for f in owners if f["fault"] in HELD_OUT_IDS})),
    )


def _facts(incident: Incident, before: Sequence[IncidentEvent], at: datetime) -> list[str]:
    """What an operator saw before the escalation: monitoring's lines and the actions
    with their answers. Never who did them, and nothing written by whoever worked the
    incident (a reason, a summary): that would tell the arm."""
    lines = []
    for event in before:
        d, when = event.details, _clock(event.at)
        if event.event == Event.OPENED:
            evidence = "".join(f"{key} {value}; " for key, value in d["evidence"].items())
            lines.append(f"{when} monitoring raised: {d['detail']} ({evidence}rule: "
                         f"{d['threshold']})")  # fmt: skip
        elif event.event == Event.REOPENED and event.actor == "detector":
            lines.append(f"{when} raised again: {d['reason']}")
        elif event.event == Event.SYMPTOM_SEEN:
            lines.append(f"{when} seen again: {d['detail']}")
        elif event.event == Event.ACTION_APPLIED and d["action"] != "escalate":
            lines.append(f"{when} {d['action']} {_parameters(d['parameters'])}: {d['answer']}")
        elif event.event == Event.VERIFICATION:
            lines.append(f"{when} checked {d['checked']}: {'passed' if d['passed'] else 'failed'}")
        elif event.event == Event.CLOSED:
            lines.append(f"{when} closed as {d['outcome']}")
    minutes = (at - incident.opened_at).total_seconds() / 60
    lines.append(f"{_clock(at)} escalated, {minutes:.0f} min after the incident was opened")
    return lines


def _parameters(parameters: Mapping[str, Any]) -> str:
    return "(" + ", ".join(f"{key}={value}" for key, value in parameters.items()) + ")"


def _clock(moment: datetime) -> str:
    return moment.strftime("%H:%M:%S")


def _owners(truth: Mapping[str, Any], incident_id: str) -> list[Mapping[str, Any]]:
    """The placed problems this incident was attributed to (faults/attribution.py)."""
    return [
        fault
        for fault in truth["faults"]
        if incident_id in (fault.get("outcome", {}).get("incidents") or {}).get("incidents", [])
    ]


def _truth(owners: Sequence[Mapping[str, Any]], incident_id: str, at: datetime) -> list[str]:
    """Per problem: what it is and its cause (the catalog's words), what was drawn for
    this run (a variant: whether an unlock works...), what was expected, and how the
    scoring counted this escalation (an escalation a runbook asks for on a normal
    situation is not a false positive: the reviewer should not have to guess)."""
    if not owners:
        return ["Nothing was placed on this charger: no problem to find here."]
    lines = []
    for fault in owners:
        spec = FAULTS[fault["fault"]].spec
        where = fault["charger"] + (
            f" connector {fault['connector']}" if fault["connector"] else ""
        )
        lines.append(f"{spec.id}, {spec.name}, on {where}. Cause: {spec.cause}")
        drawn = {k: v for k, v in (fault.get("cause") or {}).items() if k != "id_tag"}
        if drawn:
            lines.append("Drawn for this run: " + _parameters(drawn).strip("()"))
        lines.append(f"Expected: {fault['expected_decision']}. Minimal fix: {spec.minimal_fix}")
        for action in fault.get("outcome", {}).get("actions", []):
            if (
                action["incident"] == incident_id
                and action["action"].startswith("Escalation")
                and datetime.fromisoformat(action["at"]) == at
            ):
                why = f" ({action['why']})" if action["why"] else ""
                lines.append(f"The scoring counted this escalation as: {action['counted_as']}{why}")
    return lines


# --- The draw -----------------------------------------------------------------------------


def draw(items: Sequence[Item], seed: int, quotas: Mapping[str, int]) -> list[Item]:
    """The sample, in the order of the sheet."""
    rng = random.Random(seed)
    chosen = []
    for writer in (SCRIPT, AGENT):
        chosen += _stratified([i for i in items if i.writer == writer], quotas[writer], rng)
    rng.shuffle(chosen)
    return chosen


def _stratified(items: list[Item], quota: int, rng: random.Random) -> list[Item]:
    left, picked = list(items), []

    def take(candidates: list[Item]) -> None:
        one = rng.choice(candidates)
        left.remove(one)
        picked.append(one)

    for fault_id in sorted({h for item in items for h in item.held_out}):
        candidates = [item for item in left if fault_id in item.held_out]
        if candidates and len(picked) < quota:
            take(candidates)
    strata = sorted({item.stratum for item in items})
    rng.shuffle(strata)
    while left and len(picked) < quota:
        for stratum in strata:
            candidates = [item for item in left if item.stratum == stratum]
            if candidates and len(picked) < quota:
                take(candidates)
    return picked


def item_ids(count: int) -> list[str]:
    return [f"E-{n:02d}" for n in range(1, count + 1)]


# --- The files ----------------------------------------------------------------------------


def sheet(items: Sequence[Item]) -> str:
    lines = [
        "# Escalation review",
        "",
        f"{len(items)} escalations, each as the technician received it, with what monitoring",
        "and the operator saw before it, and the ground truth (which whoever wrote it never",
        "saw). Who wrote it is hidden. Score each one in scores.yaml: yes or no on each",
        "criterion, and a note if useful.",
        "",
        *RUBRIC,
        "",
        f"*{LIMIT}*",
        "",
    ]
    for item_id, item in zip(item_ids(len(items)), items, strict=True):
        where = f"connector {item.connector}" if item.connector else "the whole charger"
        lines += [
            f"## {item_id}",
            "",
            f"**To the technician.** Charger {item.charger}, {where}. Family: *{item.family}*.",
            "",
            *(f"> {line}" for line in item.diagnosis.splitlines() or [""]),
            "",
            "**What was seen before it**",
            "",
            *(f"- {fact}" for fact in item.facts),
            "",
            "**Ground truth**",
            "",
            *(f"- {line}" for line in item.truth),
            "",
        ]
    return "\n".join(lines)


def form(count: int) -> str:
    lines = [
        "# Escalation review: one entry per item of escalations.md.",
        "# Each criterion: yes or no. note: optional, free text.",
        "",
    ]
    for item_id in item_ids(count):
        lines += [f"{item_id}:", *(f"  {criterion}:" for criterion in CRITERIA), '  note: ""', ""]
    return "\n".join(lines)


def key(items: Sequence[Item], seed_from: str, seed: int, quotas: Mapping[str, int],
        everything: Sequence[Item]) -> dict[str, Any]:  # fmt: skip
    """Who wrote each item, and how it was drawn. Not for the reviewer's eyes."""
    strata: dict[str, Counter[str]] = defaultdict(Counter)
    for item in everything:
        strata[item.writer][f"{item.arm} / {item.family}"] += 1
    hidden = ("facts", "truth", "diagnosis")
    return {
        "seed_from": seed_from,
        "review_seed": seed,
        "quotas": dict(quotas),
        "pool": {writer: dict(sorted(counts.items())) for writer, counts in strata.items()},
        "items": [
            {"id": item_id, **{k: v for k, v in asdict(item).items() if k not in hidden}}
            for item_id, item in zip(item_ids(len(items)), items, strict=True)
        ],
    }


def write_review(
    campaign_folder: Path,
    out: Path,
    set_seed: int,
    seed_from: str,
    quotas: Mapping[str, int] | None = None,
) -> list[Item]:
    """Draw and write the sheet, the form and the key. Refuses to overwrite a sheet or a
    form: one may already have been filled."""
    quotas = quotas or {SCRIPT: SCRIPT_ITEMS, AGENT: AGENT_ITEMS}
    for path in (out / SHEET, out / SCORES):
        if path.exists():
            raise FileExistsError(f"{path} exists: move it away to draw again")
    campaign = load(campaign_folder)
    everything = pool(campaign)
    seed = review_seed(set_seed)
    chosen = draw(everything, seed, quotas)
    out.mkdir(parents=True, exist_ok=True)
    (out / SHEET).write_text(sheet(chosen), encoding="utf-8")
    (out / SCORES).write_text(form(len(chosen)), encoding="utf-8")
    document = key(chosen, seed_from, seed, quotas, everything)
    (campaign_folder / KEY).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return chosen


# --- Scoring ----------------------------------------------------------------------------------


class ScoresError(Exception):
    """The form does not match the key, or an answer is missing."""


def join(campaign_folder: Path, scores_file: Path) -> dict[str, Any]:
    """The filled form joined to the key: review.json in the campaign's folder, with each
    item's answers and, per writer, how many yes on each criterion."""
    hidden = json.loads((campaign_folder / KEY).read_text(encoding="utf-8"))
    answers = yaml.safe_load(scores_file.read_text(encoding="utf-8")) or {}
    expected = [item["id"] for item in hidden["items"]]
    if sorted(answers) != sorted(expected):
        raise ScoresError(f"the form's items {sorted(answers)} are not the key's {expected}")
    missing = [
        f"{item_id} {criterion}"
        for item_id in expected
        for criterion in CRITERIA
        if not isinstance((answers[item_id] or {}).get(criterion), bool)
    ]
    if missing:
        raise ScoresError("answer yes or no: " + ", ".join(missing))
    items = [
        {**item, **{c: answers[item["id"]][c] for c in CRITERIA},
         "note": answers[item["id"]].get("note") or ""}
        for item in hidden["items"]
    ]  # fmt: skip
    document = {
        "review_seed": hidden["review_seed"],
        "items": items,
        "summary": summary(items),
        "limit": LIMIT,
    }
    (campaign_folder / JOINED).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return document


def summary(items: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, dict[str, int]]]:
    """Per writer and criterion: {"yes": k, "of": n}."""
    counts: dict[str, dict[str, dict[str, int]]] = {}
    for item in items:
        per = counts.setdefault(item["writer"], {c: {"yes": 0, "of": 0} for c in CRITERIA})
        for criterion in CRITERIA:
            per[criterion]["of"] += 1
            per[criterion]["yes"] += int(item[criterion])
    return counts


# --- The command ------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m ocpp_ops.eval.review",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    drawing = commands.add_parser("draw", help="draw the escalations to review")
    drawing.add_argument("campaign", type=Path, help="a campaign's folder")
    drawing.add_argument("--out", type=Path, required=True, help="where the sheet goes")
    source = drawing.add_mutually_exclusive_group(required=True)
    source.add_argument("--seed-record", type=Path, help="test_set/drand.json (eval/drand.py)")
    source.add_argument("--dev", action="store_true", help="the public development seed")
    drawing.add_argument("--script-items", type=int, default=SCRIPT_ITEMS)
    drawing.add_argument("--agent-items", type=int, default=AGENT_ITEMS)
    scoring = commands.add_parser("score", help="join the filled form to the key")
    scoring.add_argument("campaign", type=Path, help="a campaign's folder")
    scoring.add_argument("scores", type=Path, help="the filled scores.yaml")
    args = parser.parse_args(argv)
    prog = "python -m ocpp_ops.eval.review"

    if args.command == "draw":
        if args.dev:
            set_seed, seed_from = DEV_SEED, f"development seed {DEV_SEED}"
        else:
            record = json.loads(args.seed_record.read_text(encoding="utf-8"))
            set_seed, seed_from = int(record["test_seed"]), f"test seed in {args.seed_record}"
        quotas = {SCRIPT: args.script_items, AGENT: args.agent_items}
        try:
            chosen = write_review(args.campaign, args.out, set_seed, seed_from, quotas)
        except FileExistsError as error:
            sys.exit(f"{prog}: {error}")
        writers = Counter(item.writer for item in chosen)
        print(f"{len(chosen)} escalations ({writers[SCRIPT]} by the script, {writers[AGENT]} "
              f"by the agent) in {args.out / SHEET}; fill {args.out / SCORES}")  # fmt: skip
        return
    try:
        document = join(args.campaign, args.scores)
    except ScoresError as error:
        sys.exit(f"{prog}: {error}")
    for writer, per in document["summary"].items():
        said = ", ".join(f"{c} {n['yes']}/{n['of']}" for c, n in per.items())
        print(f"{writer}: {said}")
    print(f"joined in {args.campaign / JOINED}; tables: python -m ocpp_ops.eval.results "
          f"{args.campaign}")  # fmt: skip


if __name__ == "__main__":
    main()
