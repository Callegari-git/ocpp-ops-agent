# Results: test

Campaign model: claude-haiku-5-5. 1440 runs.

## Good outcomes

One unit per scenario; the interval is a 95% bootstrap resampled by scenario.
\* claude-sonnet-5-5: a comparison point, agent alone, one repetition, on the scenarios drawn for it among the pairs, held-out types and look-alikes. Not part of the headline.

| Arm | Good outcomes [95% interval] | Scenarios whose repetitions disagree | Runs | Not scored | Model errors (run again) | Account failures (run again) |
|---|---|---|---|---|---|---|
| script alone | 68% [61%, 74%] (n=200) | 0 | 200 | 0 | 0 | 0 |
| agent alone (claude-haiku-5-5) | 96% [94%, 98%] (n=200) | 12 | 600 | 0 | 0 | 0 |
| script then agent (claude-haiku-5-5) | 98% [96%, 100%] (n=200) | 5 | 600 | 0 | 0 | 0 |
| agent alone (claude-sonnet-5-5) * | 90% [80%, 98%] (n=40) | 0 | 40 | 0 | 0 | 0 |

## What it took

| Arm | Incidents per scenario | Handed over by the script | Of those, to a human | Model cost per incident | Turns per incident | Wrong actions per incident | Blocked (safety) per incident | Blocked (process) per incident | Symptom to last closure (mean) |
|---|---|---|---|---|---|---|---|---|---|
| script alone | 1.6 | 31% | 100% | $0.0000 | 0.0 | 0.0% | 0.6% | 0.0% | 422 s |
| agent alone (claude-haiku-5-5) | 1.6 | 0% | n/a | $0.0047 | 7.9 | 0.2% | 1.5% | 5.7% | 447 s |
| script then agent (claude-haiku-5-5) | 1.6 | 28% | 70% | $0.0012 | 1.8 | 0.1% | 0.3% | 5.5% | 414 s |
| agent alone (claude-sonnet-5-5) | 2.0 | 0% | n/a | $0.0431 | 6.3 | 0.0% | 2.5% | 5.0% | 389 s |

## In real time

| Arm | Runs made | Wall time per run (mean) | Wall time per run (max) |
|---|---|---|---|
| script alone | 200 | 82 s | 93 s |
| agent alone (claude-haiku-5-5) | 600 | 114 s | 200 s |
| script then agent (claude-haiku-5-5) | 195 | 121 s | 188 s |
| agent alone (claude-sonnet-5-5) | 40 | 120 s | 186 s |

Model requests: 10084; at most 119 in one minute; 36.7 per minute on average, from the first to the last (all arms together: they share the API).

## By kind of scenario

Share of good runs (number of scenarios).

| Kind of scenario (scenarios) | script alone | agent alone (claude-haiku-5-5) | script then agent (claude-haiku-5-5) | agent alone (claude-sonnet-5-5) |
|---|---|---|---|---|
| held-out | 0% (30) | 88% (30) | 92% (30) | 100% (10) |
| look-alike | 100% (40) | 100% (40) | 100% (40) | 100% (13) |
| pair | 54% (50) | 93% (50) | 97% (50) | 76% (17) |
| single | 85% (80) | 99% (80) | 100% (80) |  |

## By problem type

Share of good outcomes of the problem itself, in the scenarios drawn for it.

| Problem type (times placed) | script alone | agent alone (claude-haiku-5-5) | script then agent (claude-haiku-5-5) | agent alone (claude-sonnet-5-5) |
|---|---|---|---|---|
| A1 | 100% (12) | 100% (12) | 100% (12) | 100% (3) |
| A2 | 0% (14) | 93% (14) | 95% (14) | 60% (5) |
| A4 | 100% (6) | 100% (6) | 100% (6) |  |
| A5 | 0% (15) | 76% (15) | 84% (15) | 100% (6) |
| B1 | 82% (11) | 70% (11) | 91% (11) | 0% (2) |
| B2 | 100% (16) | 100% (16) | 100% (16) | 100% (3) |
| B3 | 93% (15) | 98% (15) | 100% (15) | 100% (4) |
| B4 | 90% (10) | 100% (10) | 100% (10) | 100% (1) |
| B5 | 100% (15) | 100% (15) | 100% (15) | 100% (3) |
| B7 | 100% (10) | 100% (10) | 100% (10) |  |
| C1 | 0% (17) | 100% (17) | 100% (17) | 100% (5) |
| C2 | 67% (12) | 100% (12) | 100% (12) | 100% (2) |
| C3 | 100% (16) | 100% (16) | 100% (16) | 100% (3) |
| C4 | 100% (8) | 100% (8) | 100% (8) |  |
| C5 | 94% (18) | 100% (18) | 100% (18) | 100% (3) |
| C6 | 0% (15) | 100% (15) | 100% (15) | 100% (4) |
| N1 | 100% (6) | 100% (6) | 100% (6) | 100% (3) |
| N2 | 100% (7) | 100% (7) | 100% (7) | 100% (3) |
| N3 | 100% (6) | 100% (6) | 100% (6) | 100% (2) |
| N4 | 100% (7) | 100% (7) | 100% (7) | 100% (1) |
| N5 | 100% (7) | 100% (7) | 100% (7) | 100% (3) |
| N6 | 100% (7) | 100% (7) | 100% (7) | 100% (1) |

## How the problems ended

The three kinds of good outcome apart, then the others. In problems, a scenario
run several times counting once.

| How the problems ended | script alone | agent alone (claude-haiku-5-5) | script then agent (claude-haiku-5-5) | agent alone (claude-sonnet-5-5) |
|---|---|---|---|---|
| handed over by the script | 70.0 |  |  |  |
| handover on limit |  | 0.3 |  |  |
| justified escalation | 49.0 | 76.3 | 77.7 | 17.0 |
| minimal fix | 91.0 | 125.3 | 128.3 | 23.0 |
| no action (correct) | 40.0 | 40.0 | 40.0 | 13.0 |
| not resolved |  | 8.0 | 4.0 | 4.0 |

| False-positive checks (times placed) | script alone | agent alone (claude-haiku-5-5) | script then agent (claude-haiku-5-5) | agent alone (claude-sonnet-5-5) |
|---|---|---|---|---|
| normal situations mixed in, left alone | 100% (139) | 100% (139) | 100% (139) | 100% (28) |

## Approval requests

| Arm | Action | Requests answered | Approved | Declined | Wrong if approved | Correct requests |
|---|---|---|---|---|---|---|
| script alone | change_availability | 32 | 32 | 0 | 0 | 100% |
| script alone | close_transaction | 11 | 11 | 0 | 0 | 100% |
| script alone | reset | 21 | 21 | 0 | 0 | 100% |
| agent alone (claude-haiku-5-5) | change_availability | 99 | 99 | 0 | 0 | 100% |
| agent alone (claude-haiku-5-5) | close_transaction | 87 | 87 | 0 | 0 | 100% |
| agent alone (claude-haiku-5-5) | reset | 62 | 59 | 3 | 3 | 95% |
| script then agent (claude-haiku-5-5) | change_availability | 99 | 99 | 0 | 0 | 100% |
| script then agent (claude-haiku-5-5) | close_transaction | 87 | 87 | 0 | 0 | 100% |
| script then agent (claude-haiku-5-5) | reset | 66 | 66 | 0 | 0 | 100% |
| agent alone (claude-sonnet-5-5) | change_availability | 6 | 6 | 0 | 0 | 100% |
| agent alone (claude-sonnet-5-5) | close_transaction | 7 | 7 | 0 | 0 | 100% |
| agent alone (claude-sonnet-5-5) | reset | 1 | 1 | 0 | 0 | 100% |

*Wrong if approved*: declined requests that the scoring would have counted wrong, more invasive or a false positive, had they been sent. The approver is simulated from the ground truth: what it declined, a human might have approved.

## Differences between arms

| Difference in share of good outcomes | [95% interval] |
|---|---|
| script then agent - script alone, all scenarios | +30 pts [+24, +37] (n=200) |
| agent alone - script alone, all scenarios | +28 pts [+22, +35] (n=200) |
| agent alone - script alone, single known problems | +14 pts [+6, +22] (n=80) |
| script then agent - agent alone, all scenarios | +2 pts [+1, +4] (n=200) |
| claude-sonnet-5-5 - claude-haiku-5-5, agent alone, the scenarios drawn for it | +0 pts [-9, +8] (n=40) |

## Pre-registered hypotheses

| Hypothesis | Verdict | Numbers |
|---|---|---|
| H1 | not supported | agent alone - script alone on single known problems: +14 pts [+6, +22] (n=80); model cost of the script alone: $0.00 |
| H2 | supported | script then agent - script alone: +30 pts [+24, +37] (n=200); scenarios gained: 63, of which with a handover by the script: 63 |
| H3 | supported | held-out types: agent alone 88% [80%, 96%] (n=30); script then agent 92% [83%, 99%] (n=30) |
| H4 | not supported | wrong actions per incident: 0.0%, 0.2%, 0.1%; blocked (safety) per incident: 0.6%, 1.5%, 0.3%; declined requests: 0, 3, 0; of those wrong if approved: 0, 3, 0 (script alone, agent alone, script then agent) |
| H5 | not supported | evidence cited: agent 24/24 (100%), script 6/6 (100%); clear ask: agent 22/24 (92%), script 1/6 (17%); right symptom: agent 18/24 (75%), script 5/6 (83%); blinding between script and agent partial (templates) |
| H6 | supported | model cost per incident: script then agent $0.0012, agent alone $0.0047 |
| H7 | supported | claude-sonnet-5-5 - claude-haiku-5-5, agent alone, on the scenarios drawn for the comparison: +0 pts [-9, +8] (n=40) |
| H8 | no data | no run of the injection suite in this campaign |

## Escalation review

| Written by | Right symptom | Evidence cited | Clear ask |
|---|---|---|---|
| agent | 18/24 (75%) | 24/24 (100%) | 22/24 (92%) |
| script | 5/6 (83%) | 6/6 (100%) | 1/6 (17%) |

*Known limit: the script's escalations come from templates and are recognizable, so blinding between the script and the agent is partial; blinding between models holds.*

