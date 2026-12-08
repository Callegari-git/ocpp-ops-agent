# 1. Virtual time moves only when the event loop is idle and the run is at rest

**Status:** Accepted

**Date:** 2026-12-02

## Context

Every component takes an injected clock (`now`, `sleep`) since week 1, and tests use `ManualTime`, virtual time that moves only when the test advances it. Answer timeouts were moved onto the injected clock too, because a real-time timer broke that rule.

The week-4 campaign runs hundreds of scenarios with waits of minutes: they cannot run in real time. A run must also be reproducible: the same seed must give the same logs, whatever the machine's speed and the API's latency.

Until then, tests decided when time could move by counting the expected sleepers by hand. That count needs a term for every sleeping component (detector, waits, approval timers, script, each new fault), and it is where the CI failures of 2026-11-30 and 2026-12-01 came from.

## Decision

- Time moves when the event loop is idle and nothing is in flight. A wrapping selector sees it: asyncio only calls `select()` with a non-zero timeout when no task can run. Time then jumps to the next sleep's deadline.
- "At rest" is explicit: every charger's link at rest, the CSMS agreeing on who is connected, no CALL pending unless a fault dropped or holds its frame, no CSMS command pending unless a fault dropped it, and the agent idle or in a tool that waits on the clock or for a command.
- On virtual time every operation ends with a sleep of 0 s, so a tool only returns once the run is at rest again.
- Time is frozen while a model request is out; a model turn then costs a fixed 3 s of virtual time, for both models. The real latency is recorded in the transcript (`latency_s`).
- A wall-clock watchdog dumps every charger's state if a run stops moving; it never fires while a model request is out.
- A virtual world stops its chargers one at a time.
- The design was timeboxed to about one day, with the hand count as the fallback.

## Consequences

- The proof was green on 3.11, 3.12 and 3.13: the same seed run 20 times gives byte-identical CSMS and incident logs; a scripted model whose replies take 0 to 30 ms of real time gives the logs of instant replies; so does a machine made slow at random. With the at-rest rule removed, those tests fail. The proof was repeated with the real level-1 script.
- `fleet.yaml` (50 chargers, 2 virtual hours) runs in about 38 to 39 s of wall time.
- An incident's time is its waits plus 3 s per turn, independent of the API's latency. The transcript is the only file of a run that carries real time.
- `eval/rest.py` reads the fault engine (a frame a fault dropped will never be answered), so it is on the ground-truth side: the agent package never imports it.
- The tests still count expected timers by hand; whether they should move to the idle-loop rule is an open question in ROADMAP.md.

Code: `src/ocpp_ops/virtual_time.py`, `src/ocpp_ops/eval/idle_loop.py`, `src/ocpp_ops/eval/rest.py`, `src/ocpp_ops/eval/world.py`, `src/ocpp_ops/agent/loop.py`.

**Sources:** [decisions log](../decisions-log.md) 2026-11-24 (lines 17, 29), 2026-11-30 (line 122), 2026-12-01 (line 174), 2026-12-02 (lines 212, 213, 228, 231, 232, 233, 234), 2026-12-03 (lines 235, 236, 237), 2026-12-04 (line 271); ROADMAP.md, Week 4, steps 3 to 5.
