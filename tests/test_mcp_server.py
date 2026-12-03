"""The MCP server: the tools it lists, a call through a real MCP client reaching the
operations (with their guardrails), and the Streamable HTTP transport."""

import asyncio
import json
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from agent_helpers import YES, Desk, make_desk
from fakes import CsmsHarness, wait_until
from ground_truth_guard import ground_truth_in
from ocpp_ops.agent.incidents import Event, IncidentLog, Symptom
from ocpp_ops.agent.mcp_server import INSTRUCTIONS, SERVER_NAME, TOOLS, build_server, serve_http
from ocpp_ops.agent.operations import Operations
from ocpp_ops.agent.views import MAX_RESULT_CHARS, size
from ocpp_ops.virtual_time import ManualTime
from session_helpers import boot, start_session
from sim import make_charger, running

WITHOUT_INCIDENT = {"list_runbooks", "read_runbook"}


@pytest.fixture
async def desk(time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path) -> AsyncIterator[Desk]:
    charger = make_charger(sim_csms.url, time)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        with IncidentLog(tmp_path / "incidents.jsonl", time) as log:
            desk = make_desk(time, sim_csms, log)
            desk.charger = charger
            yield desk


def _connect(desk: Desk) -> Client:
    """A real MCP client connected in-process, as the agent connects. Entered with `async
    with` inside the test: the client must be entered and exited in the same task, which a
    pytest fixture does not guarantee."""
    return Client(build_server(desk.ops))


def _result(result: Any) -> dict[str, Any]:
    assert not result.is_error, result.content
    return dict(result.structured_content)


# --- What the server offers ----------------------------------------------------------------------


async def test_the_server_lists_the_operator_tools(desk: Desk) -> None:
    async with _connect(desk) as client:
        assert client.server_info is not None and client.server_info.name == SERVER_NAME
        assert client.instructions == INSTRUCTIONS
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert sorted(tools) == sorted(TOOLS) == [
            "change_availability", "change_configuration", "choose_runbook", "close_incident",
            "close_transaction", "escalate", "get_charger", "get_configuration",
            "get_incident_history", "get_maintenance_schedule", "get_messages",
            "get_standard_sheet", "get_transactions", "list_chargers", "list_runbooks",
            "read_runbook",
            "record_verification", "reset_charger", "unlock_connector", "wait",
        ]  # fmt: skip
        for name, tool in tools.items():
            assert tool.description == TOOLS[name]
            schema = tool.input_schema
            assert schema["type"] == "object"
            # Every tool is used under an incident, except reading the runbooks.
            assert ("incident_id" in schema.get("required", [])) == (
                name not in WITHOUT_INCIDENT
            ), name


async def test_schemas_come_from_the_operations_signatures(desk: Desk) -> None:
    async with _connect(desk) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        reset = tools["reset_charger"].input_schema
        assert reset["required"] == ["incident_id", "charger_id", "kind", "reason"]
        messages = tools["get_messages"].input_schema
        assert messages["required"] == ["incident_id", "charger_id"]
        assert messages["properties"]["limit"] == {
            "default": 20,
            "title": "Limit",
            "type": "integer",
        }
        assert set(messages["properties"]) == {
            "incident_id", "charger_id", "connector_id", "types", "last_minutes", "since", "until",
            "limit",
        }  # fmt: skip


def test_every_tool_is_an_async_operation() -> None:
    """mcp 2 runs a synchronous tool on a worker thread: the operations must stay on the
    event loop that owns the CSMS."""
    for name in TOOLS:
        assert asyncio.iscoroutinefunction(getattr(Operations, name)), name


async def test_what_the_agent_is_shown_names_nothing_of_the_catalog(desk: Desk) -> None:
    """Tool names, descriptions, schemas and the server's instructions are in the agent's
    context: operator words only."""
    async with _connect(desk) as client:
        listing = await client.list_tools()
        shown = json.dumps([tool.model_dump(by_alias=True, mode="json") for tool in listing.tools])
        assert ground_truth_in(shown) == []
        assert ground_truth_in(f"{SERVER_NAME} {INSTRUCTIONS}") == []


# --- Calls through MCP reach the operations -----------------------------------------------------


async def test_a_read_through_mcp_is_the_bounded_view(desk: Desk) -> None:
    async with _connect(desk) as client:
        incident = desk.incident(Symptom.HEARTBEAT, None)
        charger = _result(
            await client.call_tool(
                "get_charger", {"incident_id": incident.id, "charger_id": "CP_1"}
            )
        )
        assert charger["connected"] is True and len(charger["connectors"]) == 3
        messages = _result(
            await client.call_tool(
                "get_messages", {"incident_id": incident.id, "charger_id": "CP_1", "limit": 2}
            )
        )
        assert (
            messages["shown"].endswith("messages, 2 shown") and size(messages) <= MAX_RESULT_CHARS
        )
        runbook = _result(await client.call_tool("read_runbook", {"name": "RB-00-general-rules"}))
        assert runbook["text"].startswith("# RB-00 General rules")
        # On the incident's record, as when called directly.
        read = [e.details["tool"] for e in incident.events if e.event == Event.EVIDENCE_READ]
        assert read == ["get_charger", "get_messages"]


async def test_a_dangerous_action_through_mcp_is_blocked(desk: Desk) -> None:
    async with _connect(desk) as client:
        assert desk.charger is not None
        await start_session(desk.time, desk.charger, connector_id=2)
        incident = desk.incident(Symptom.FAULTED, 1, "RB-02-connector-faulted")
        arguments = {
            "incident_id": incident.id,
            "charger_id": "CP_1",
            "kind": "soft",
            "reason": "Faulted",
        }
        result = _result(await client.call_tool("reset_charger", arguments))

        assert (result["outcome"], result["rule"]) == ("blocked", "reset_with_active_transaction")
        assert desk.sent("Reset") == []
        assert incident.events[-1].event == Event.ACTION_BLOCKED


async def test_an_approved_action_through_mcp_is_applied(desk: Desk) -> None:
    async with _connect(desk) as client:
        incident = desk.incident(Symptom.METER, 2, "RB-06-meter-values")
        desk.approver.answers = [YES]
        arguments = {
            "incident_id": incident.id, "charger_id": "CP_1", "connector_id": 2,
            "in_service": False, "reason": "the meter does not count",
        }  # fmt: skip
        result = _result(await client.call_tool("change_availability", arguments))
        assert result == {
            "outcome": "applied",
            "action": "change_availability",
            "answer": "Accepted",
        }
        assert [request.action for request in desk.approver.requests] == ["change_availability"]
        assert len(desk.sent("ChangeAvailability")) == 1


async def test_bad_arguments_never_reach_the_operation(desk: Desk) -> None:
    async with _connect(desk) as client:
        incident = desk.incident(Symptom.FAULTED, 1, "RB-02-connector-faulted")
        events = len(incident.events)
        missing = await client.call_tool("reset_charger", {"incident_id": incident.id})
        assert missing.is_error and "charger_id" in missing.content[0].text
        wrong_type = await client.call_tool(
            "unlock_connector",
            {
                "incident_id": incident.id,
                "charger_id": "CP_1",
                "connector_id": "one",
                "reason": "x",
            },
        )
        assert wrong_type.is_error
        unknown = await client.call_tool("delete_everything", {})
        assert unknown.is_error
        assert len(incident.events) == events and desk.sent("Reset") == []


async def test_a_wait_through_mcp_runs_on_the_virtual_clock(desk: Desk) -> None:
    async with _connect(desk) as client:
        incident = desk.incident(Symptom.HEARTBEAT, None)
        started = desk.time()
        call = client.call_tool(
            "wait", {"incident_id": incident.id, "seconds": 30, "reason": "settle"}
        )
        result = _result(await desk.let_pass(call))
        assert result["waited_s"] == 30.0 and (desk.time() - started).total_seconds() == 30


# --- Streamable HTTP ----------------------------------------------------------------------------


@pytest.mark.slow
async def test_another_mcp_client_can_reach_the_server_over_http(desk: Desk) -> None:
    """The same server over Streamable HTTP on localhost (real time, a real socket)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    serving = asyncio.create_task(serve_http(build_server(desk.ops), port=port))

    def listening() -> bool:
        with socket.socket() as attempt:
            return attempt.connect_ex(("127.0.0.1", port)) == 0

    try:
        await wait_until(listening, within=10)
        async with Client(f"http://127.0.0.1:{port}/mcp") as remote:
            assert len((await remote.list_tools()).tools) == len(TOOLS)
            runbooks = _result(await remote.call_tool("list_runbooks", {}))
            assert len(runbooks["runbooks"]) == 8
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)
