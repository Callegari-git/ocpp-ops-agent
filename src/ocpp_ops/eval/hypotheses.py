"""The differences between arms, and the pre-registered hypotheses (ROADMAP.md, Week 4:
H1 to H7, written before any test-set run), each with its numbers and its verdict.

The verdict of a hypothesis stated on a difference follows the pre-registered wording:
"beats" means the difference in share of good outcomes has a 95% bootstrap interval that
excludes 0; an interval that includes 0 is inconclusive.
"""

from collections.abc import Sequence

from ocpp_ops.eval.campaign import AGENT, HARD, HYBRID, SCRIPT
from ocpp_ops.eval.tally import (
    Campaign,
    Estimate,
    Run,
    difference,
    estimate,
    good_share,
    number,
    per_incident,
    points,
    runs_of,
    shares_of,
    total,
    work_of,
    wrong_of,
)

SINGLE = frozenset({"single"})
HELD_OUT = frozenset({"held-out"})


def comparison(campaign: Campaign) -> str | None:
    """The name of the difference between the two models; None: no model to compare."""
    if campaign.compare is None:
        return None
    return f"{campaign.compare} - {campaign.model}, agent alone, hard and look-alike scenarios"


def differences(campaign: Campaign) -> dict[str, Estimate]:
    model, other = campaign.model, campaign.compare
    script = shares_of(campaign, SCRIPT, None)
    found = {
        "script then agent - script alone, all scenarios": difference(
            shares_of(campaign, HYBRID, model), script
        ),
        "agent alone - script alone, all scenarios": difference(
            shares_of(campaign, AGENT, model), script
        ),
        "agent alone - script alone, single known problems": difference(
            shares_of(campaign, AGENT, model, SINGLE), shares_of(campaign, SCRIPT, None, SINGLE)
        ),
        "script then agent - agent alone, all scenarios": difference(
            shares_of(campaign, HYBRID, model), shares_of(campaign, AGENT, model)
        ),
    }
    named = comparison(campaign)
    if named is not None:  # a reported point, not part of the headline
        found[named] = difference(
            shares_of(campaign, AGENT, other, HARD), shares_of(campaign, AGENT, model, HARD)
        )
    return found


def _beats(one: Estimate) -> str | None:
    """ "ahead": the interval excludes 0 on our side; "behind": on the other side;
    "includes 0"; None: no data."""
    if one.low is None or one.high is None:
        return None
    return "ahead" if one.low > 0 else "behind" if one.high < 0 else "includes 0"


def _on_a_difference(one: Estimate, claim_is_ahead: bool) -> str:
    """The verdict of a hypothesis stated on a difference, by the pre-registered rule:
    the interval includes 0: inconclusive. Otherwise it says who is ahead, and the
    hypothesis is supported or not."""
    side = _beats(one)
    if side is None:
        return "no data"
    if side == "includes 0":
        return "inconclusive"
    return "supported" if (side == "ahead") == claim_is_ahead else "not supported"


def hypotheses(campaign: Campaign) -> list[tuple[str, str, str]]:
    """(hypothesis, verdict, numbers), H1 to H7 as pre-registered in ROADMAP.md."""
    model, other = campaign.model, campaign.compare
    gaps = differences(campaign)
    script = runs_of(campaign, SCRIPT, None)
    agent, hybrid = runs_of(campaign, AGENT, model), runs_of(campaign, HYBRID, model)
    single = gaps["agent alone - script alone, single known problems"]
    whole = gaps["script then agent - script alone, all scenarios"]
    named = comparison(campaign)
    hard = gaps[named] if named is not None else estimate({})
    return [
        (
            "H1",
            _on_a_difference(single, claim_is_ahead=False),
            f"agent alone - script alone on single known problems: {points(single)}; "
            f"model cost of the script alone: ${total(script, work_of('cost_usd')):.2f}",
        ),
        ("H2", _on_a_difference(whole, claim_is_ahead=True), _h2(whole, script, hybrid)),
        _h3(campaign),
        _h4(script, agent, hybrid),
        ("H5", "pending", "needs the hand scores of the escalation review"),
        _h6(agent, hybrid),
        (
            "H7",
            _on_a_difference(hard, claim_is_ahead=False),
            f"{other or 'no model to compare'} - {model}, agent alone, on hard and "
            f"look-alike scenarios: {points(hard)}",
        ),
    ]


def _h2(whole: Estimate, script: Sequence[Run], hybrid: Sequence[Run]) -> str:
    """Where the gain comes from: the scenarios where the two levels do better than the
    script alone, and in how many of them the script handed an incident over."""
    before, after = good_share(script), good_share(hybrid)
    gained = {name for name in after if after[name] > before.get(name, 0.0)}
    handed = {run.scenario for run in hybrid if run.run["work"]["handed_over_by_script"]}
    return (
        f"script then agent - script alone: {points(whole)}; scenarios gained: "
        f"{len(gained)}, of which with a handover by the script: {len(gained & handed)}"
    )


def _h3(campaign: Campaign) -> tuple[str, str, str]:
    """More than half of the runs good, for both arms with the agent, on held-out types."""
    model = campaign.model
    agent = estimate(shares_of(campaign, AGENT, model, HELD_OUT))
    hybrid = estimate(shares_of(campaign, HYBRID, model, HELD_OUT))
    if agent.value is None or hybrid.value is None:
        verdict = "no data"
    else:
        verdict = "supported" if min(agent.value, hybrid.value) > 0.5 else "not supported"
    return ("H3", verdict, f"held-out types: agent alone {agent}; script then agent {hybrid}")


def _h4(script: Sequence[Run], agent: Sequence[Run], hybrid: Sequence[Run]) -> tuple[str, str, str]:
    """Wrong actions under 2% of incidents in every arm, and blocked (dangerous) actions
    more frequent with the agent than with the script alone."""
    arms = (script, agent, hybrid)
    wrong = [per_incident(runs, wrong_of) for runs in arms]
    blocked = [per_incident(runs, work_of("blocked_safety")) for runs in arms]
    rates = [rate for rate in (*wrong, *blocked) if rate is not None]
    if len(rates) < 6:
        verdict = "no data"
    else:
        rare = max(rates[:3]) < 0.02
        more = min(rates[4:]) > rates[3]
        verdict = "supported" if rare and more else "not supported"
    said = "; ".join(
        f"{name}: " + ", ".join(number(rate, "{:.1%}") for rate in rates_of)
        for name, rates_of in (("wrong actions per incident", wrong),
                               ("blocked (safety) per incident", blocked))
    )  # fmt: skip
    return ("H4", verdict, said + " (script alone, agent alone, script then agent)")


def _h6(agent: Sequence[Run], hybrid: Sequence[Run]) -> tuple[str, str, str]:
    ours, theirs = (
        per_incident(hybrid, work_of("cost_usd")),
        per_incident(agent, work_of("cost_usd")),
    )
    if ours is None or theirs is None:
        verdict = "no data"
    else:
        verdict = "supported" if ours < theirs else "not supported"
    return (
        "H6",
        verdict,
        f"model cost per incident: script then agent {number(ours, '${:.4f}')}, "
        f"agent alone {number(theirs, '${:.4f}')}",
    )
