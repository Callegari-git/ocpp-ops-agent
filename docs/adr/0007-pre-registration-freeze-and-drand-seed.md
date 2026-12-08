# 7. Pre-registered hypotheses, a freeze tag, and a test seed from drand

**Status:** Accepted

**Date:** 2026-12-04

## Context

Runbooks, script and prompt are all tuned on the scenarios we look at: only unseen seeds and unseen problem types say whether a result generalizes. A result read without a prior claim can always be told as a success. A test seed taken from the freeze commit's hash is controlled by the author, who could grind it.

## Decision

- **Hypotheses H1 to H8** are written in ROADMAP.md (Week 4, "Pre-registered hypotheses") before any test-set run, each reported as supported, not supported or inconclusive, never reworded or dropped after the first test-set run. "Beats" means the 95% interval of the difference excludes 0; "does not beat" is a non-superiority test with a 10-point margin.
- Every change came before the freeze and any test-set run: the non-superiority wording (2026-12-04), the resizing to a 200-scenario test set and H8, the injection suite (2026-12-07). Rewriting H1 because the dev set contradicted it was considered and rejected.
- **The freeze** is a git tag on the script, the agent, the scoring and the generator. After it, only harness fixes that do not change a run, each listed in the results. A scoring error found after the freeze is fixed openly: the rule changes, every run of every arm is rescored, and the fix is listed with its effect.
- **The test seed** comes from a drand quicknet round named in the freeze commit, at least 1 hour after the tag is pushed. The round is fetched from two relays that must agree; the randomness must be the SHA-256 of the signature; seed = first 8 bytes of `sha256(freeze commit + ":" + randomness)`. No BLS signature check. Tests never touch the network.
- Held-out problem types (A5, C6) are kept out of the runbooks, the script, the agent and the development scenarios, checked by a guard test.

## Consequences

- The Week 4 section of ROADMAP.md is the pre-registration: frozen code points to it, and it stays unchanged.
- The seed cannot be chosen: it did not exist when the code was frozen (round 34630513, see ROADMAP.md).
- What each hypothesis could show at the test set's sizes was written before the test (`python -m ocpp_ops.eval.power`).
- [docs/results/week4.md](../results/week4.md) says how to check the seed against the public drand API.

Code: `src/ocpp_ops/eval/drand.py`, `src/ocpp_ops/eval/hypotheses.py`, `src/ocpp_ops/eval/power.py`, `src/ocpp_ops/eval/generator.py`, `src/ocpp_ops/faults/held_out.py`.

**Sources:** [decisions log](../decisions-log.md) 2026-12-01 (lines 146, 177, 181), 2026-12-02 (lines 220, 221), 2026-12-04 (lines 254, 272, 276, 277, 291, 293), 2026-12-07 (lines 309, 310, 313); ROADMAP.md, Week 4.
