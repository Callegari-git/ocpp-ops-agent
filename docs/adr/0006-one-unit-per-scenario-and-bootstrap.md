# 6. One unit per scenario, and a bootstrap resampled by scenario

**Status:** Accepted

**Date:** 2026-12-02

## Context

The headline metric is the share of good outcomes (minimal fix, justified escalation, correct "no action"), never shown without the cost per incident and the blocked and wrong actions. A scenario can hold two problems and look-alikes on other chargers, and runs 3 times per arm.

Counted per problem, a quiet charger left alone would inflate every arm's rate. The 3 repetitions of one scenario are not independent: resampling runs would make the interval too narrow.

## Decision

- **One unit per scenario.** A run is good only if every placed problem ended as a minimal fix or a correct "no action", nothing was done elsewhere, and no action was wrong. Look-alikes mixed into a run count as false-positive checks only. Any action on a charger or connector with no placed problem is a false positive.
- The run's verdict (good, not good with its reasons, or not scored) is computed once, by `evaluate_run`; a good outcome says which kind it is (`good_as`).
- A scenario's value is the share of its scored repetitions that are good; an arm's share is the mean of its scenarios' values.
- **The 95% interval** is a percentile bootstrap resampled by scenario (repetitions stay together), 10,000 draws from a fixed seed, standard library only. A difference between two arms resamples the scenarios both have as pairs.

## Consequences

- The tables read only `run.json` and `result.json`; they never re-run the scoring.
- Runs not scored (model error, account failure, too short, nothing to work on) are left out and counted.
- The number of scenarios whose repetitions disagree is reported with the rate.
- The hypotheses' "beats" and "does not beat" are defined on these intervals ([ADR 7](0007-pre-registration-freeze-and-drand-seed.md)).

Code: `src/ocpp_ops/faults/evaluate.py`, `src/ocpp_ops/eval/tally.py`, `src/ocpp_ops/eval/results.py`.

**Sources:** [decisions log](../decisions-log.md) 2026-12-01 (line 178), 2026-12-02 (lines 223, 225, 226), 2026-12-04 (lines 251, 252, 253, 289).
