# 10. Model errors and account failures are not scored

**Status:** Accepted

**Date:** 2026-12-03

## Context

There is no fallback model, and a model refusal is a handover. A campaign runs 6 runs in parallel, so its requests can hit a rate limit; an API failure is not a decision of the agent's. Scored as a handover, it would count against the agent. Excluding every failure, though, would hide defects of our own.

## Decision

- **Model error** (2026-12-03, narrowed 2026-12-04): a request that fails after the SDK's retries with a passing failure, a rate limit (429), a request timeout (408), any 5xx, no connection or no answer in time, is its own result. It is excluded from scoring and run again by the campaign, 3 times at most. Campaign runs let the SDK retry 5 times instead of 2.
- A request the API refuses for what it is (400 invalid or too long, 404, 409, 413, 422...) is a failure of our system: it stays "handover without conclusion" and is scored.
- **Account failure** (2026-12-07): 401, 403, 402, `billing_error`, the spend-limit codes, and a 400 whose message says "credit balance is too low" are not scored either. The first one stops new model runs in the campaign (runs in flight finish, the script's go on); the run is set aside as `rep-<n>.account-failure-<k>`, which does not count among the 3 model errors, and the same command run again completes the set.
- `is_transient` and `is_account` classify the SDK's exceptions; the handover's cause says which.

## Consequences

- A refused request is not hidden: run again it gives the same refusal, and it may be a defect of ours (a prompt that grows too long).
- Credit running out mid-campaign cannot score the following agent runs on the frozen test set as failures.
- Model errors and account failures are counted apart in the results.

Code: `src/ocpp_ops/agent/anthropic_model.py`, `src/ocpp_ops/agent/model.py`, `src/ocpp_ops/eval/campaign.py`, `src/ocpp_ops/eval/tally.py`.

**Sources:** [decisions log](../decisions-log.md) 2026-12-01 (line 171), 2026-12-03 (line 238), 2026-12-04 (lines 240, 287), 2026-12-07 (line 317).
