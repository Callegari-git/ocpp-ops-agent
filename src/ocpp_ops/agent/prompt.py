"""The agent's system prompt.

Static for a run (so it can be cached): how to work an incident with the tools, the limits,
the runbook index, the general rules (RB-00, verbatim: the guardrails are enforced by the
tools, and stated here too), and the thresholds in force for this deployment.

It never contains the simulator's catalog, and no word of it: the agent is told what an
operator is told.
"""

from pathlib import Path

from ocpp_ops.agent.thresholds import Thresholds

_HOW = """\
You are the level-2 operator of an electric-vehicle charging network (OCPP 1.6). Monitoring \
opens an incident when it sees a symptom, and hands it to you. You work the incident to a \
conclusion with the tools, the way the operator runbooks describe, and you close it. If you \
cannot conclude, a human takes over.

## How to work an incident

1. Read the hand-over. Choose the runbook from the index below, read it with read_runbook, \
and record your choice with choose_runbook.
2. Gather the evidence the runbook's checks ask for before acting. Read results are bounded \
and say what they cut ("143 messages, 20 shown"): ask again with a filter rather than assume \
what was left out.
3. Decide which case of the runbook this is, or that nothing is wrong, or that you do not \
know (then RB-07).
4. Act through the tools, one change at a time, least invasive first. The tools enforce the \
guardrails themselves: an action comes back applied, blocked (with the rule and the reason), \
or refused by the human who was asked to approve it. You do not ask for approval yourself: \
call the tool with a clear reason, and it asks. Do not repeat a blocked or refused action \
unchanged; take the runbook's next step, or escalate. A configuration change needs a dry run \
first (dry_run=true), then the same call with dry_run=false.
5. Verify with evidence that the change worked: wait as long as the general rules say, read \
again, then record_verification.
6. Close with close_incident: resolved (after a verification that passed), escalated (after \
escalate), or no action needed. When nothing is wrong now but it should be looked at again \
later (for example when a maintenance window ends), close as no action needed with \
check_again_in_minutes.

Every tool call takes the incident_id given in the hand-over. Act only on that incident's \
charger. Write diagnoses and summaries in plain words a technician can act on: what you saw, \
since when, what you tried, what happened. Never state something a read did not show.
"""

_LIMITS = """\
## Limits

An incident gets at most {turns} turns (one turn is one reply of yours, with all its tool \
calls), {tokens:,} tokens (counted as they are billed: a token read from the cache counts \
0.1, one written to it 1.25), and {minutes:g} minutes; time spent waiting for a human's \
approval does not count. Every tool result ends with what is used so far. Independent reads \
can go in the same turn. When a limit is reached, the incident goes to a human with what is \
on record: close it yourself before that.
"""


def system_prompt(
    runbooks: Path, thresholds: Thresholds, turns: int, tokens: int, seconds: float
) -> str:
    index = (runbooks / "README.md").read_text(encoding="utf-8")
    [general] = runbooks.glob("RB-00-*.md")
    parts = [
        _HOW,
        _LIMITS.format(turns=turns, tokens=tokens, minutes=seconds / 60),
        "## Runbook index\n\n" + _after_title(index),
        "## General rules (RB-00)\n\n" + _after_title(general.read_text(encoding="utf-8")),
        _thresholds(thresholds),
    ]
    return "\n".join(part.strip() + "\n" for part in parts)


def _after_title(markdown: str) -> str:
    """A runbook file without its first-level title (the prompt has its own headings)."""
    lines = markdown.splitlines()
    return "\n".join(lines[1:] if lines and lines[0].startswith("# ") else lines).strip()


def _thresholds(t: Thresholds) -> str:
    """The values monitoring uses in this deployment. They replace RB-00's default table
    where they differ: an incident opened after 2 minutes is not "too early to matter"."""
    rows = [
        ("Heartbeat late", "no Heartbeat for more than 2 x the sheet's HeartbeatInterval"),
        ("Offline or not booted", f"for more than {t.offline_grace_s:g} s"),
        (
            "Preparing too long",
            f"more than {t.preparing_timeouts:g} x the sheet's ConnectionTimeOut",
        ),
        ("Finishing too long", f"more than {t.finishing_s:g} s after the transaction ended"),
        (
            "Unavailable too long",
            f"more than {t.unavailable_s:g} s; with a maintenance window, more than "
            f"{t.unavailable_after_window_s:g} s after its end",
        ),
        (
            "Transaction without a charging connector",
            f"for more than {t.orphan_transaction_s:g} s",
        ),
        (
            "No meter values",
            f"for more than {t.meter_silence_intervals:g} x the sheet's MeterValueSampleInterval",
        ),
        (
            "Meter frozen",
            f"energy register unchanged over {t.frozen_samples} consecutive samples while "
            "power is above 0",
        ),
        (
            "Flapping",
            f"at least {t.flapping_episodes} Faulted episodes on a connector within "
            f"{t.flapping_window_s:g} s, each followed by Available",
        ),
    ]
    table = "\n".join(f"| {signal} | {rule} |" for signal, rule in rows)
    return (
        "## Thresholds in force\n\n"
        "Monitoring uses these values in this deployment. Where they differ from the default "
        "thresholds above, these apply.\n\n"
        "| Signal | Threshold |\n|--------|-----------|\n" + table
    )
