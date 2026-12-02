"""The operator tools as a real MCP server (official `mcp` SDK, 2.x).

It only gives the operations (operations.py) names, descriptions and schemas: every rule
is in the operations, so any MCP client gets the same guardrails, approvals and incident
log as the agent. Tool names and descriptions are in operator words: they are in the
agent's context, and never name the simulator's own catalog.

Two ways to reach it:
- in-process: `mcp.Client(server)`. The agent runs in the process that owns the CSMS, so
  this is how it connects, and how tests do.
- Streamable HTTP on localhost (serve_http), for another MCP client. SSE is superseded in
  mcp 2 and stdio would need a process of its own, which could not hold the CSMS.

Every tool is an async method: mcp 2 runs synchronous tools on a worker thread, and the
operations must stay on the event loop that owns the CSMS.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.mcpserver import MCPServer

from ocpp_ops.agent.operations import Operations

SERVER_NAME = "charging-operations"
INSTRUCTIONS = (
    "Tools to work incidents on an OCPP 1.6 charging network: reads of the fleet, of a "
    "charger's messages, transactions and configuration, of the standard sheet, the "
    "maintenance schedule, the incident history and the operator runbooks; and actions on "
    "a charger. Every tool except the two runbook reads takes the incident_id it is used "
    "under. Read results are bounded and say what they cut (e.g. '143 messages, 20 "
    "shown'). An action's result has an outcome: applied (with the charger's answer), "
    "dry_run, blocked (a rule, with the reason), refused (the approver said no), "
    "no_answer_from_approver, no_answer (the charger), not_sent (the charger is not "
    "connected) or error. Actions that need a human's approval ask for it themselves."
)

# name -> description. The name is also the Operations method.
TOOLS: dict[str, str] = {
    "list_chargers": (
        "The fleet at a glance: counts, and the chargers with something notable (offline, "
        "late heartbeat, a connector Faulted or Unavailable, an error code). "
        "only_notable=false lists every charger."
    ),
    "get_charger": (
        "One charger as the CSMS knows it now: connection, last boot and heartbeat, each "
        "connector's status, error code and how long it has been in that status, active "
        "transactions, recorded anomalies."
    ),
    "get_messages": (
        "The charger's OCPP message history from the CSMS log, most recent last: the last "
        "20 by default (limit, 50 at most). Filters: connector_id; types (OCPP actions such "
        "as StatusNotification, or events such as DISCONNECTED); a time window, either "
        "last_minutes or since / until as ISO timestamps. The result says how many "
        "messages matched and how many are shown."
    ),
    "get_transactions": (
        "The charger's active transactions with their last meter samples, and its last "
        "finished ones. connector_id narrows it to one connector."
    ),
    "get_configuration": (
        "Ask the charger for its configuration now (GetConfiguration), shown next to the "
        "standard sheet's values. keys: the keys wanted; all of them if omitted."
    ),
    "get_standard_sheet": (
        "The standard configuration sheet of the charger's model: the value each key should have."
    ),
    "get_maintenance_schedule": (
        "The charger's maintenance windows (planned work), each with its start, its end, "
        "and whether it is upcoming, running or ended."
    ),
    "get_incident_history": (
        "Earlier and current incidents of a charger (of one connector, if given): what was "
        "seen, tried, blocked, and how each was closed."
    ),
    "list_runbooks": "The operator runbooks: names and titles.",
    "read_runbook": "One runbook, whole. name: as given by list_runbooks.",
    "wait": (
        "Let time pass before verifying (180 s at most per call), then say what the "
        "incident's charger sent meanwhile."
    ),
    "choose_runbook": (
        "Record which runbook this incident is worked under, and why. runbook: a name from "
        "list_runbooks, or its number such as RB-02."
    ),
    "record_verification": (
        "Record what was checked after acting, and whether the behaviour followed "
        "(passed). Blocked when it is too early to tell after a configuration change."
    ),
    "close_incident": (
        "Close the incident. outcome: resolved, escalated or no action needed. With no "
        "action needed, check_again_in_minutes asks for the incident to come back then if "
        "the symptom is still there."
    ),
    "change_configuration": (
        "ChangeConfiguration on the incident's charger. With dry_run=true: read the key "
        "and say what would happen, changing nothing; this is required before the change "
        "itself. A value other than the standard sheet's needs a human's approval."
    ),
    "change_availability": (
        "ChangeAvailability on a connector (0: the whole charger): in_service=true puts it "
        "back in service, false takes it out. Needs a human's approval."
    ),
    "unlock_connector": (
        "UnlockConnector: release a connector's cable lock. Blocked during a transaction "
        "on that connector."
    ),
    "reset_charger": (
        "Reset the charger. kind: soft or hard. Needs a human's approval; blocked in "
        "several situations, and the result says which."
    ),
    "close_transaction": (
        "Close a transaction in the CSMS's own records, with an estimated end at the last "
        "known meter reading. Nothing is sent to the charger. Needs a human's approval."
    ),
    "escalate": (
        "Hand the problem to a technician. family: connector hardware failure, "
        "intermittent connector failure, firmware does not keep configuration, charger "
        "unresponsive, meter failure, or other. diagnosis: what you saw, since when, what "
        "you tried, what happened."
    ),
}


def build_server(operations: Operations) -> MCPServer:
    """An MCP server whose tools are the operations. Input schemas come from the methods'
    own signatures; results are the operations' dictionaries (structured content)."""
    server: MCPServer = MCPServer(name=SERVER_NAME, instructions=INSTRUCTIONS)
    for name, description in TOOLS.items():
        tool: Callable[..., Awaitable[dict[str, Any]]] = getattr(operations, name)
        server.add_tool(tool, name=name, description=description)
    return server


async def serve_http(server: MCPServer, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Serve over Streamable HTTP at http://host:port/mcp until cancelled. Localhost by
    default: there is no authentication (out of scope for v1)."""
    await server.run_streamable_http_async(host=host, port=port)
