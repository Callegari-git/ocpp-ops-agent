# 9. An isolation check of everything the agent sees

**Status:** Accepted

**Date:** 2026-12-01

## Context

The agent must diagnose from what a real operator sees. The ground truth lives only in the fault engine, the scenario files and the result files. The agent never gets filesystem access, only MCP tools, and the standard config sheet is the only config document it may read. Text can still leak in three ways: fixed text, text built at run time, and code that reads what it must not.

## Decision

- **Static guard:** the system prompt, tool names, descriptions and schemas, handover text, approval prompt, symptom families and the runbooks carry no catalog id and no engine word.
- **Dynamic guard:** everything the model was sent, and the incident log, are checked. The model transcript, kept for every run, is part of it.
- **By construction:** no module under `ocpp_ops/agent/` imports `ocpp_ops.faults` or `ocpp_ops.eval` (an AST test).
- The patterns live in `src/ocpp_ops/eval/isolation.py`, shared by the tests and by `make e2e`, which checks its own transcripts and fails on a leak. JSONL logs are checked on their decoded strings.
- What the model was **sent** is a leak; what the model **wrote** is shown apart. A word in what the model was sent counts as the model's own when it sits in at least 40 characters the model wrote earlier in the run. "fault" is no longer an engine word.

## Consequences

- Each campaign run records its isolation check in `run.json`; runs whose check failed are left out of the tables and listed.
- A guard that failed on a model's own vocabulary would be ignored; separating sent from written keeps it meaningful.
- `python -m ocpp_ops.eval.recheck <campaign>` checks a campaign's transcripts again with the current guard and rewrites the tables. The 2026-12-07 rule cleared three dev runs flagged because the model was shown its own summary.

Code: `src/ocpp_ops/eval/isolation.py`, `src/ocpp_ops/eval/recheck.py`, `src/ocpp_ops/agent/transcript.py`, `tests/ground_truth_guard.py`, `tests/test_agent_loop.py`.

**Sources:** [decisions log](../decisions-log.md) 2026-11-30 (line 88), 2026-12-01 (lines 153, 190, 196), 2026-12-02 (lines 205, 206), 2026-12-04 (line 289), 2026-12-07 (lines 306, 307).
