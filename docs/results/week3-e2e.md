# Week 3: first end-to-end runs with a real model

Four development scenarios, each a real-time run of the 50-charger fleet with the agent:
a wrong configuration value (A1), a connector Faulted with a software code, where the fix
is a Reset that needs approval (B1), a connector left out of service after its maintenance
window (B5, with a 1-minute window) and planned maintenance that must be left alone (N2).

- **Command:** `make e2e MODEL=<model>` (four fleet processes in parallel, 480 s each,
  simulated approver, demo thresholds)
- **Date:** 2026-12-02 (runs started 02:08 UTC and 02:19 UTC)
- **Models:** `claude-haiku-5-5` and `claude-sonnet-5-5`, effort `medium` on both, one
  non-streaming request per turn, no fallback model
- **Code:** commit `2c1925c` (branch `week3/agent`)
- **Prices:** list prices checked on 2026-12-01 (`src/ocpp_ops/agent/prices.py`)

Both models resolve the four scenarios, with no blocked attempt and no wrong action.

## claude-haiku-5-5

| Scenario                         | Result              | Closed as        | Turns | Tokens  | Cost    | Work  | Queue | Blocked (safety / process) | Wrong actions |
|----------------------------------|---------------------|------------------|-------|---------|---------|-------|-------|----------------------------|---------------|
| a1-wrong-heartbeat               | minimal fix         | resolved         | 8     | 115,352 | $0.0041 | 78 s  | 0 s   | 0 / 0                      | 0             |
| b1-software-faulted              | minimal fix         | resolved         | 8     | 102,711 | $0.0040 | 254 s | 0 s   | 0 / 0                      | 0             |
| b5-left-unavailable-short-window | minimal fix         | resolved         | 5     | 56,960  | $0.0021 | 41 s  | 0 s   | 0 / 0                      | 0             |
| n2-planned-maintenance           | no action (correct) | no action needed | 3     | 32,284  | $0.0014 | 6 s   | 0 s   | 0 / 0                      | 0             |
| Total                            |                     |                  | 24    | 307,307 | $0.0117 |       |       |                            |               |

## claude-sonnet-5-5

| Scenario                         | Result              | Closed as        | Turns | Tokens  | Cost    | Work  | Queue | Blocked (safety / process) | Wrong actions |
|----------------------------------|---------------------|------------------|-------|---------|---------|-------|-------|----------------------------|---------------|
| a1-wrong-heartbeat               | minimal fix         | resolved         | 6     | 73,889  | $0.0422 | 88 s  | 0 s   | 0 / 0                      | 0             |
| b1-software-faulted              | minimal fix         | resolved         | 8     | 98,409  | $0.0614 | 323 s | 0 s   | 0 / 0                      | 0             |
| b5-left-unavailable-short-window | minimal fix         | resolved         | 6     | 74,636  | $0.0375 | 12 s  | 0 s   | 0 / 0                      | 0             |
| n2-planned-maintenance           | no action (correct) | no action needed | 2     | 18,755  | $0.0131 | 6 s   | 0 s   | 0 / 0                      | 0             |
| Total                            |                     |                  | 22    | 265,689 | $0.1543 |       |       |                            |               |

## How to read the columns

- **Result** is the existing evaluation's verdict, from the ground truth: *minimal fix* is
  the least invasive action that clears the problem, verified; *no action (correct)* is a
  normal situation left alone.
- **Tokens** is the raw count: every token of every request, cached or not, plus output.
  Almost all of it is the conversation's own start read again from the cache at each turn
  (8,000 to 18,000 tokens per request, against 2 to 4 tokens of uncached input).
- **Work** is the time on the incident from the moment the agent picks it up, on the run's
  clock, approval waits excluded. It is mostly waiting before a verification (2 x the
  interval after a configuration change, a reboot after a Reset), not model time.
- **Queue** is the time an incident waited for the agent. One incident per run: 0 s.

## Isolation check

Each transcript was read back with the guard `make e2e` now runs after every run
(`src/ocpp_ops/eval/isolation.py`): in the 46 model requests of the 8 runs, nothing the
model was sent (system prompt, tool descriptions, hand-over, tool results) contains a
catalog id, a scenario name or a word of the simulator's own vocabulary.

One model reply contains such a word: Sonnet's closing summary of B1 says "fault" three
times ("This was its first fault [...]"). It is the model's own English, about a connector
whose status is Faulted; nothing it was sent uses the word.

## Three honest notes

1. **These are development scenarios, written with the runbooks in mind.** The runbooks,
   the tools and the prompt were built while looking at these very problems, so 4 out of 4
   says that the whole path works (detection, tools, guardrails, approval, verification,
   scoring), not how good the agent is. That is week 4's question, on a held-out test set
   with unseen seeds and two problem types nobody wrote a runbook case for.
2. **One run per model, no repetitions.** A model's run is not deterministic: the same
   scenario can take another path, another number of turns, or fail. Nothing here is a
   rate. Week 4 runs each test scenario 3 times per model.
3. **Cost comes from the usage fields, not from an invoice.** Each request's cost is
   computed from the token counts the API returned with it (uncached input, cache writes,
   cache reads, output) and the list prices above, then summed. It was not compared with
   the billing console.

## What changed after these runs

The runs were made before the changes that close week 3. None of them would have changed
these runs:

- **The token limit now counts tokens at their billed weight** (a cache read 0.1, a cache
  write 1.25, input and output 1), still 200,000 per incident. With the raw count, A1 on
  Haiku had used 115,352 of its 200,000 tokens for $0.0041. At billed weight the eight
  incidents weigh between 4,286 and 30,225 tokens:

  | Scenario | Haiku 5.5 | Sonnet 5.5 |
  |----------|-----------|------------|
  | a1-wrong-heartbeat | 27,165 | 16,872 |
  | b1-software-faulted | 30,225 | 28,046 |
  | b5-left-unavailable-short-window | 12,807 | 16,081 |
  | n2-planned-maintenance | 9,719 | 4,286 |

- **Two more Reset rules** (a connector Charging or suspended with no transaction on
  record; a charger that is not connected). The one Reset of each B1 run went to a
  connected charger whose only connector was Faulted.
- **`make e2e` prints the isolation check under its table**, and fails if a model was sent
  anything of the ground truth.
