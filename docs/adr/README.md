# Architecture decision records

The decisions an engineer reading the code needs, one per file (Michael Nygard's format). The full history, with every decision and its reason in date order, is in [the decisions log](../decisions-log.md); each ADR cites the lines it comes from.

| # | Decision | In one line |
|---|----------|-------------|
| [0001](0001-virtual-time-moves-when-the-run-is-at-rest.md) | Virtual time moves only when the event loop is idle and the run is at rest | Whole runs on a virtual clock, byte-identical for a seed whatever the machine or the API's latency |
| [0002](0002-guardrails-in-one-operations-layer.md) | Guardrails as one pure function, in one Operations layer | RB-00 as `decide(action, facts)`, enforced on the only path to the CSMS, shared by the script and the agent |
| [0003](0003-hand-written-tool-loop-and-mcp-server.md) | A hand-written tool loop, with the tools as a real MCP server | One request per turn, limits per incident, every rule in the tools |
| [0004](0004-append-only-incident-log.md) | An append-only incident log, shared by every level | One JSONL line per event: the audit trail, the handover record and the evaluation's input |
| [0005](0005-three-arms-and-copied-hybrid-runs.md) | Three arms, and hybrid runs without a handover copied | Script alone, agent alone, script then agent; a hybrid run with no handover is the script's run |
| [0006](0006-one-unit-per-scenario-and-bootstrap.md) | One unit per scenario, and a bootstrap by scenario | A run is good as a whole; intervals resample scenarios, not runs |
| [0007](0007-pre-registration-freeze-and-drand-seed.md) | Pre-registered hypotheses, a freeze tag, a drand seed | Claims written and code frozen before a test seed nobody could choose |
| [0008](0008-simulated-approver-and-wrong-if-approved.md) | A simulated approver, and the "wrong if approved" column | One Approver interface; what the oracle declined is reported |
| [0009](0009-isolation-check-of-what-the-agent-sees.md) | An isolation check of everything the agent sees | Static, dynamic and import guards keep the ground truth out of the agent's context |
| [0010](0010-model-errors-and-account-failures-not-scored.md) | Model errors and account failures are not scored | API and account failures are rerun or stop the campaign; refused requests stay scored |
