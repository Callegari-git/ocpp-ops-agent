# 3. A hand-written tool loop, with the tools as a real MCP server

**Status:** Accepted

**Date:** 2026-12-01

## Context

The agent works one incident at a time, through operator tools, under limits that keep its cost bounded and predictable. The official `anthropic` and `mcp` SDKs were approved as new dependencies, instead of hand-written HTTP and protocol code; a real MCP server can be used from any MCP client, which is part of what the project shows.

## Decision

- **The loop** (`agent/loop.py`): one incident at a time from a queue. A turn is one model request; its tool calls run in order through the MCP client, and all their results go back in one message, ending with a budget line (`[used so far: turn 6/15, 71K/200K tokens, 3:10/10:00]`). Every rule (guardrails, approval, verification before closing) is in the tools, not in the loop. The conversation is append-only.
- **Limits per incident:** 15 turns, 200,000 tokens at billed weight, 20 minutes on the run's clock (time waiting for a human excluded). They are checked before each request. At a limit, a refusal, a failed model call or a second reply without tools, the incident is handed to a human with a summary built from its record, with no further model call.
- **The tool server** (`agent/mcp_server.py`, `mcp` 2.x): registers the operations on an `MCPServer`. The agent connects in-process with `mcp.Client(server)`; `serve_http()` exposes the same server over Streamable HTTP. Every tool is async, because mcp 2 runs synchronous tools on a worker thread and the operations must stay on the loop that owns the CSMS.
- **Tool results are bounded:** about 2,000 tokens each; message history filtered and limited to the last 20 messages by default; a result always says what it cut.
- **The model client** (`agent/anthropic_model.py`): one non-streaming Messages request per turn, effort `medium` on both models, no fallback model, one cache breakpoint at the end of the system prompt. The system prompt holds RB-00 verbatim and the runbook index, never the fault catalog.
- **CI** uses a scripted model (`tests/fake_model.py`) that replays tool calls; no real model call in CI.

## Consequences

- Any MCP client gets the same guardrails, approvals and incident log as the agent.
- A stuck agent costs a bounded amount and ends in a handover, not in a loop. The model can pace itself because it is told what it has used.
- The same request goes to both models, so the comparison is like for like.
- CI is free, deterministic and offline; only the model's judgment is left for real runs.
- `serve_http()` is not offered by the fleet CLI in v1: uvicorn takes over Ctrl+C while it serves (open question in ROADMAP.md).

Code: `src/ocpp_ops/agent/loop.py`, `src/ocpp_ops/agent/mcp_server.py`, `src/ocpp_ops/agent/anthropic_model.py`, `src/ocpp_ops/agent/prompt.py`, `src/ocpp_ops/agent/views.py`, `tests/fake_model.py`.

**Sources:** [decisions log](../decisions-log.md) 2026-12-01 (lines 157, 159, 160, 162, 185, 187, 188, 189, 191, 192), 2026-12-02 (lines 203, 214).
