# 8. A simulated approver, and the "wrong if approved" column

**Status:** Accepted

**Date:** 2026-12-01

## Context

Risky actions need a human's approval. The demo needs a human visibly in the loop without a UI; the evaluation campaign must be reproducible. Autonomy should be earned per action type from measured evidence, not granted up front.

## Decision

- **One `Approver` interface.** In the demo, a y/n prompt in the operator console (action, charger, connector, reason). In evaluation, a simulated approver built from the ground truth, answering through the same interface: the agent cannot tell a person from it.
- It answers "approved" or "declined" and nothing else: a free-text reason would be a channel for ground truth. What a fault would approve is declared on the catalog side (`Fault.approvable`). The simulated approver is on the ground-truth side: the agent package never imports it.
- An approval times out after 5 minutes on the run clock, and time waiting for a human does not count in the incident's time limit. A request that got no answer is left out of the "correct approval requests" metric and counted apart.
- **What it declined is reported** (2026-12-07): per arm and action, the requests declined, and "wrong if approved", the declined requests whose action, sent, would have been counted wrong, more invasive or a false positive.
- The injection suite runs with an approver that approves everything, so the guardrails alone stand in the way.

## Consequences

- Every request and its answer are recorded; the share of correct approval requests per action type is a metric.
- An oracle approver can hide what the guardrails alone would have let through; "wrong if approved" shows how much the results lean on it, without changing the arms.
- On the dev set, none of the 94 approval requests was declined.

Code: `src/ocpp_ops/agent/approval.py`, `src/ocpp_ops/eval/approver.py`, `src/ocpp_ops/faults/catalog.py`, `src/ocpp_ops/faults/evaluate.py`.

**Sources:** [decisions log](../decisions-log.md) 2026-12-01 (lines 144, 154, 167, 171, 182, 186), 2026-12-07 (lines 306, 311, 313).
