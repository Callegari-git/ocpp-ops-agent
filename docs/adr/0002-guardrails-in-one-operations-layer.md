# 2. Guardrails as one pure function, enforced in one Operations layer shared by the script and the agent

**Status:** Accepted

**Date:** 2026-12-01

## Context

The CSMS's commands are mechanism only, with no safety logic, so that the rule-based baseline and the agent use the same raw tools. The guardrails had to live above them.

A prompt is a request, not a control: safety must hold whatever the model writes. The rules are the table of RB-00 (reads and escalation free; ChangeConfiguration to the sheet's value automatic after a dry-run; ChangeAvailability and Reset with approval; Reset blocked with any active transaction, at most one Soft and one Hard per charger per incident, Hard only after a Soft without effect; and so on).

## Decision

- `agent/guardrails.py` is the RB-00 table as code: one pure function, `decide(action, facts)`, returns allowed, needs approval, or blocked with the rule and the reason. Pure functions first, so each rule has a direct test before any model or MCP code exists.
- `agent/operations.py` is the only path from a tool to the CSMS. An action is proposed, checked by the guardrails, sent for approval if needed, checked again just before sending (things change while a human decides), then applied. Each step is an incident event, and the result carries an outcome (applied, dry_run, blocked, refused, no_answer_from_approver, no_answer, not_sent, error).
- The MCP server only gives the operations names and schemas. The level-1 script is a client of the same `Operations` (actor `script`): same guardrails, approvals and incident log.
- Rules that can be checked mechanically are enforced, not left to the prompt: "a Soft Reset without effect" is decided from the registry and the detector; a Reset only under a runbook that has one; none on a safety or temperature code; none while a connector is charging or the charger is not connected.
- Each `Operations` counts its own commands, for the at-rest rule ([ADR 1](0001-virtual-time-moves-when-the-run-is-at-rest.md)).

## Consequences

- A refused action returns its reason to the agent, and every refused attempt is recorded: dangerous actions blocked are a published metric. Process blocks (a verification too early, a closure without a verification) are counted apart from safety blocks.
- Enforced guardrails make some wrong actions unreachable, so blocked attempts are reported next to wrong actions.
- The script and the agent cannot differ on the order of the checks.
- Tests keep the runbooks and the code one table.

Code: `src/ocpp_ops/agent/guardrails.py`, `src/ocpp_ops/agent/operations.py`, `src/ocpp_ops/agent/mcp_server.py`, `src/ocpp_ops/level1/script.py`, `docs/runbooks/RB-00-general-rules.md`.

**Sources:** [decisions log](../decisions-log.md) 2026-11-24 (line 22), 2026-12-01 (lines 143, 155, 169, 170, 171, 172, 183, 186), 2026-12-02 (lines 204, 216), 2026-12-04 (line 270).
