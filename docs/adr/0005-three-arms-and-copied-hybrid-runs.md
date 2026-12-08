# 5. Three arms, and hybrid runs without a handover copied from the script's

**Status:** Accepted

**Date:** 2026-12-02

## Context

Three levels were decided: a level-1 script that acts only on clear cases, the agent, and a human. The evaluation must show what each level adds and costs, closest to what an operator would deploy. A model's run is not deterministic, so each scenario is repeated 3 times; the script has no randomness.

## Decision

- Three arms: script alone, agent alone, script then agent. Same scenario files, seeds, thresholds, approver, limits and end time; only the routing of the detector's incidents differs.
- One detector hands each incident to the first level there is. When the script hands one over and the agent is behind it, the same incident is reopened with the script's cause and summary and queued for the agent. An incident the script gave up once goes straight to the agent whenever it comes back. In the script-alone arm, a handover stays with a human: its own result, neither good nor wrong.
- The script arm runs once per scenario. A hybrid run where nothing is handed over makes no model call and is the script's run; it is copied, once per repetition, and each copy is flagged `copied_from`.

## Consequences

- One incident goes from detection to closure whoever works it: the guardrails' counts and the record carry over, and the handover rate is read from the log.
- The copy is exact: the CSMS log, the incident log and the result file of such a hybrid run are byte for byte those of the script alone (tested).
- Runs that would pay to measure nothing are not made, and every arm still has as many runs of each scenario, so counts summed over runs are not skewed.
- Anything measured on the agent must tell copies apart: H8 counts only instructions the model saw, and reports copied runs separately.

Code: `src/ocpp_ops/eval/world.py`, `src/ocpp_ops/eval/campaign.py`, `src/ocpp_ops/level1/`.

**Sources:** [decisions log](../decisions-log.md) 2026-12-01 (lines 142, 175), 2026-12-02 (line 217), 2026-12-04 (lines 268, 269, 288), 2026-12-07 (line 315).
