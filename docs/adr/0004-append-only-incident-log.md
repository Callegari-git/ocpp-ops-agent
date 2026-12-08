# 4. An append-only incident log, shared by every level

**Status:** Accepted

**Date:** 2026-12-01

## Context

Every OCPP message is already logged as one JSONL line: the agent's context and the audit trail. But that log only shows what reached the charger: not what was blocked, asked for approval or concluded. The detector, the level-1 script, the agent and a human work the same problems, and each must read what the previous one saw and did.

## Decision

- The incident log is append-only JSONL, one line per event: opened, runbook chosen, evidence read, action proposed / approved / refused / blocked / applied, verification, escalated, closed, reopened. It is shared by the detector, the script, the agent and the human, and it is the audit log of every action.
- Every step of an operation is written there by `Operations` ([ADR 2](0002-guardrails-in-one-operations-layer.md)); an action on a connector is recorded with its connector.
- **Reopening:** the same charger, connector and symptom family within 1 hour (run clock) of a resolution reopens the previous incident, and the agent sees what was already tried. A closure as "no action needed" can ask for a follow-up. While an incident's escalation stands, a new episode of its symptom is appended as evidence, never a recurrence.
- A handover on a limit is written to the incident log only, never as a CSMS escalation.

## Consequences

- The evaluation reads it: closures, blocked attempts, approval requests, turns, tokens, cost and time per problem.
- A problem that comes back is visible as such: the history is the evidence that tells it from a first occurrence.
- The detector reads it too: a connector taken out of service under a standing escalation is not raised again.
- Because the agent reads incident histories, nothing in it may name the simulator's catalog: symptom families are operator words.

Code: `src/ocpp_ops/agent/incidents.py`, `src/ocpp_ops/agent/operations.py`, `src/ocpp_ops/agent/detector.py`, `src/ocpp_ops/faults/evaluate.py`.

**Sources:** [decisions log](../decisions-log.md) 2026-11-24 (line 11), 2026-12-01 (lines 156, 163, 166, 168, 194), 2026-12-04 (lines 285, 286, 292).
