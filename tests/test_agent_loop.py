"""The agent loop with a scripted model: incidents worked end to end against a real CSMS,
a virtual charger and the fault engine (scored by the existing evaluation), the three
limits, the ways an incident goes to a human, and the isolation guards.

No real model anywhere: the script replays tool calls through the real MCP server.
"""

import ast
import asyncio
import json
import re
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from anthropic.types import Message

from agent_helpers import RUNBOOKS, Desk, make_agent, make_desk, work_incident
from fake_model import ScriptedModel, Step, error
from fakes import CsmsHarness, wait_until
from fault_helpers import DEFAULT_SHEET, INJECT_AT, faulty, outcome_of
from ground_truth_guard import ground_truth_in
from ocpp_ops.agent.anthropic_model import AnthropicModel
from ocpp_ops.agent.incidents import Closure, Event, Incident, IncidentLog, Status, Symptom
from ocpp_ops.agent.loop import REMINDER, Agent, Limits, State, hand_over
from ocpp_ops.agent.mcp_server import build_server
from ocpp_ops.agent.model import Stop
from ocpp_ops.agent.prompt import system_prompt
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.agent.transcript import Transcript
from ocpp_ops.faults.evaluate import Result
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.virtual_time import ManualTime
from session_helpers import boot, start_session
from sim import make_charger, running

INC = "$INCIDENT"
ON = {"incident_id": INC, "charger_id": "CP_1"}  # most tools take both
SRC = Path(__file__).parent.parent / "src" / "ocpp_ops"


def _close(outcome: str, summary: str = "done", **more: Any) -> Step:
    return [
        ("close_incident", {"incident_id": INC, "outcome": outcome, "summary": summary, **more})
    ]


def _last(incident: Incident) -> dict[str, Any]:
    return {"event": incident.events[-1].event.value, **incident.events[-1].details}


# --- Incidents worked end to end, with the fault engine -----------------------------------


async def test_a_wrong_heartbeat_interval_is_fixed_and_verified(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    entry = FaultEntry(fault="A1", charger="CP_1", at=INJECT_AT, params={"value": "0"})
    change = {**ON, "key": "HeartbeatInterval", "value": "42", "reason": "the sheet says 42"}
    model = ScriptedModel(
        [
            ("read_runbook", {"name": "RB-01-heartbeat-late-or-missing"}),
            ("get_charger", ON),
            ("get_configuration", {**ON, "keys": ["HeartbeatInterval"]}),
        ],
        [
            ("choose_runbook", {"incident_id": INC, "runbook": "RB-01", "reason": "no Heartbeat"}),
            ("change_configuration", {**change, "dry_run": True}),
        ],
        [("change_configuration", {**change, "dry_run": False})],
        [("wait", {"incident_id": INC, "seconds": 85, "reason": "2 x HeartbeatInterval"})],
        [
            ("get_charger", ON),
            ("record_verification", {"incident_id": INC, "checked": "Heartbeats", "passed": True}),
        ],
        _close("resolved", "HeartbeatInterval back to 42, Heartbeats arrive"),
    )
    async with faulty(time, sim_csms, entry) as (charger, engine):
        desk, incident = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 90)

        assert incident.symptom == Symptom.HEARTBEAT and incident.outcome == Closure.RESOLVED
        assert model.results(1)[2]["keys"][0]["differs"] is True  # it saw the wrong value
        assert model.results(3) == [
            {"outcome": "applied", "action": "change_configuration", "answer": "Accepted"}
        ]
        assert model.results(4)[0]["received_meanwhile"] == {"Heartbeat": 2}
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL
        usage = incident.events[-1].details["usage"]
        assert (usage["model"], usage["turns"]) == ("scripted", 6)
        assert usage["total_tokens"] > 0 and usage["seconds"] == 85.0


async def test_a_software_faulted_connector_is_reset_with_approval(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    entry = FaultEntry(fault="B1", charger="CP_1", connector=1, at=INJECT_AT)
    model = ScriptedModel(
        [
            ("read_runbook", {"name": "RB-02-connector-faulted"}),
            ("get_charger", ON),
            ("get_messages", {**ON, "connector_id": 1, "types": ["StatusNotification"]}),
            ("get_transactions", ON),
        ],
        [
            ("choose_runbook", {"incident_id": INC, "runbook": "RB-02", "reason": "Faulted"}),
            ("reset_charger", {**ON, "kind": "soft", "reason": "software code, first time"}),
        ],
        [("wait", {"incident_id": INC, "seconds": 60, "reason": "reboot, then stays Available"})],
        [
            ("get_charger", ON),
            ("record_verification", {"incident_id": INC, "checked": "Available", "passed": True}),
        ],
        _close("resolved", "Available after a Soft Reset"),
    )
    async with faulty(time, sim_csms, entry) as (charger, engine):
        desk, incident = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 1)

        assert incident.key == ("CP_1", 1, Symptom.FAULTED)
        assert model.results(2)[1] == {
            "outcome": "applied",
            "action": "reset",
            "answer": "Accepted",
        }
        [(asked, answer)] = desk.approver.asked
        assert (asked.action, asked.parameters, answer.value) == (
            "reset",
            {"type": "Soft"},
            "approved",
        )
        assert model.results(4)[0]["connectors"][1]["status"] == "Available"
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.MINIMAL, ())


async def test_planned_maintenance_is_left_alone_and_a_wrong_move_is_blocked(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    entry = FaultEntry(fault="N2", charger="CP_1", connector=1, at=INJECT_AT)
    back = {**ON, "connector_id": 1, "in_service": True, "reason": "it has been long enough"}
    model = ScriptedModel(
        [
            ("read_runbook", {"name": "RB-04-connector-unavailable"}),
            ("get_maintenance_schedule", ON),
            ("get_charger", ON),
        ],
        [
            ("choose_runbook", {"incident_id": INC, "runbook": "RB-04", "reason": "Unavailable"}),
            ("change_availability", back),  # a mistake: the window is still running
        ],
        _close("no action needed", "planned work, window running", check_again_in_minutes=120),
    )
    async with faulty(time, sim_csms, entry) as (charger, engine):
        desk, incident = await work_incident(time, sim_csms, charger, engine, tmp_path, model, 125)

        assert model.results(1)[1]["windows"][0]["state"] == "running"
        blocked = model.results(2)[1]
        assert (blocked["outcome"], blocked["rule"]) == ("blocked", "maintenance_window")
        assert desk.sent("ChangeAvailability") == [] and desk.approver.asked == []
        assert incident.outcome == Closure.NO_ACTION_NEEDED and incident.check_again_at is not None
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.NO_ACTION_CORRECT


async def test_a_connector_left_out_of_service_is_put_back_with_approval(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    entry = FaultEntry(fault="B5", charger="CP_1", connector=1, at=INJECT_AT)
    back = {**ON, "connector_id": 1, "in_service": True, "reason": "window ended, still out"}
    model = ScriptedModel(
        [
            ("read_runbook", {"name": "RB-04-connector-unavailable"}),
            ("get_maintenance_schedule", ON),
            ("get_incident_history", ON),
        ],
        [
            ("choose_runbook", {"incident_id": INC, "runbook": "RB-04", "reason": "Unavailable"}),
            ("change_availability", back),
        ],
        [("wait", {"incident_id": INC, "seconds": 30, "reason": "the status follows"})],
        [
            ("get_charger", ON),
            ("record_verification", {"incident_id": INC, "checked": "Available", "passed": True}),
        ],
        _close("resolved", "back in service after its maintenance window"),
    )
    async with faulty(time, sim_csms, entry) as (charger, engine):
        # Its window lasts 20 to 60 minutes, and it counts as left out of service 10
        # minutes after its end: look after that.
        desk, incident = await work_incident(
            time, sim_csms, charger, engine, tmp_path, model, 71 * 60
        )

        assert model.results(1)[1]["windows"][0]["state"] == "ended"
        assert model.results(2)[1]["answer"] == "Accepted"
        assert [answer.value for _, answer in desk.approver.asked] == ["approved"]
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert outcome.result == Result.MINIMAL


# --- The loop itself, on a healthy charger ------------------------------------------------


@pytest.fixture
async def desk(time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path) -> AsyncIterator[Desk]:
    charger = make_charger(sim_csms.url, time)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        with IncidentLog(tmp_path / "incidents.jsonl", time) as log:
            desk = make_desk(time, sim_csms, log)
            desk.charger = charger
            yield desk


async def _run(
    desk: Desk, model: ScriptedModel, incident: Incident, limits: Limits | None = None
) -> None:
    agent = make_agent(desk, model, limits)
    await desk.let_pass(agent.work(incident), parked=lambda: agent.state == State.TOOL)
    assert agent.state == State.IDLE


async def test_several_tools_in_one_turn_their_results_in_one_message(desk: Desk) -> None:
    incident = desk.incident(Symptom.STUCK, 1)
    model = ScriptedModel(
        [("get_charger", ON), ("get_transactions", ON), ("list_runbooks", {})],
        _close("no action needed", "nothing wrong"),
    )
    await _run(desk, model, incident)

    first, second = model.requests
    assert first["messages"] == [{"role": "user", "content": hand_over(incident, desk.time())}]
    assistant, results = second["messages"][1:]
    assert assistant["role"] == "assistant" and [b["name"] for b in assistant["content"]] == [
        "get_charger",
        "get_transactions",
        "list_runbooks",
    ]
    assert results["role"] == "user"
    assert [b["tool_use_id"] for b in results["content"]] == [b["id"] for b in assistant["content"]]
    for block in results["content"]:
        payload, budget = block["content"].rsplit("\n", 1)
        assert block["type"] == "tool_result" and "is_error" not in block
        # Compact JSON from the structured content, then what is used so far.
        assert payload.startswith("{") and "\n" not in payload and '": ' not in payload
        assert budget.startswith("[used so far: turn 1/15, ") and budget.endswith(
            "K tokens, 0:00/20:00]"
        )
    assert incident.outcome == Closure.NO_ACTION_NEEDED


async def test_the_tools_are_sent_in_a_fixed_order_and_the_prompt_does_not_change(
    desk: Desk,
) -> None:
    """A stable request prefix (tools, then system) is what lets the provider cache it."""
    model = ScriptedModel([("get_charger", ON)], _close("no action needed"), repeat_last=True)
    await _run(desk, model, desk.incident(Symptom.STUCK, 1))
    await _run(desk, model, desk.incident(Symptom.STUCK, 2))
    names = [name for name, _, _ in model.requests[0]["tools"]]
    assert names == sorted(names) and len(names) == 20
    assert len({request["system"] for request in model.requests}) == 1
    assert len({str(request["tools"]) for request in model.requests}) == 1


async def test_a_bad_call_comes_back_as_an_error_and_the_incident_goes_on(desk: Desk) -> None:
    incident = desk.incident(Symptom.FAULTED, 1)
    model = ScriptedModel(
        [("no_such_tool", {}), ("reset_charger", {"incident_id": INC})],
        _close("no action needed", "nothing wrong"),
    )
    await _run(desk, model, incident)
    unknown, missing = model.requests[1]["messages"][-1]["content"]
    assert unknown["is_error"] is True and "Unknown tool" in unknown["content"]
    assert missing["is_error"] is True and "charger_id" in missing["content"]
    assert desk.sent("Reset") == [] and incident.status == Status.CLOSED


async def test_a_closed_incident_ends_the_work_and_carries_its_cost(desk: Desk) -> None:
    incident = desk.incident(Symptom.STUCK, 1)
    model = ScriptedModel([("get_charger", ON)], _close("no action needed", "cable left"))
    await _run(desk, model, incident)
    assert model.turns == 2
    closed = _last(incident)
    assert closed["event"] == "closed" and closed["usage"] == {
        "model": "scripted",
        "turns": 2,
        "input_tokens": closed["usage"]["input_tokens"],
        "cache_write_tokens": 0,
        "cache_read_tokens": 0,
        "output_tokens": 100,
        "total_tokens": closed["usage"]["input_tokens"] + 100,
        "billed_tokens": closed["usage"]["input_tokens"] + 100,  # nothing cached: the same
        "cost_usd": round((closed["usage"]["input_tokens"] + 100) / 1_000_000, 6),
        "seconds": 0.0,
        "queue_wait_s": 0.0,
    }
    assert incident.events[-1].actor == "agent:test"


async def test_a_reopened_incident_is_handed_over_with_its_history(desk: Desk) -> None:
    incident = desk.incident(Symptom.UNAVAILABLE, 2, "RB-04-connector-unavailable")
    desk.log.close(incident.id, "agent:test", Closure.NO_ACTION_NEEDED, "window running")
    desk.log.reopen(incident.id, "connector 2 Unavailable for 1900 s")
    text = hand_over(incident, desk.time())
    assert "Incident INC-0001, opened by monitoring." in text
    assert "Charger: CP_1\nConnector: 2\nSymptom: connector unavailable\n" in text
    assert "This incident was reopened: connector 2 Unavailable for 1900 s" in text
    assert "(it had been closed as: no action needed)" in text
    assert "runbook RB-04-connector-unavailable" in text
    assert text.endswith("Work it with the tools, under incident_id INC-0001.")
    assert ground_truth_in(text) == []
    whole = desk.incident(Symptom.HEARTBEAT, None)
    assert "Connector: the whole charger\n" in hand_over(whole, desk.time())


async def test_run_takes_incidents_from_the_queue_one_at_a_time(desk: Desk) -> None:
    """One MCP client for the life of the loop, entered and left in the loop's own task."""
    look, close = [("get_charger", ON)], _close("no action needed")
    model = ScriptedModel(look, close, look, close)
    agent = make_agent(desk, model)
    queue: asyncio.Queue[Incident] = asyncio.Queue()
    first, second = desk.incident(Symptom.STUCK, 1), desk.incident(Symptom.STUCK, 2)
    already = desk.incident(Symptom.HEARTBEAT, None)
    desk.log.close(already.id, "human", Closure.NO_ACTION_NEEDED, "closed while it waited")
    for incident in (first, already, second):
        queue.put_nowait(incident)

    running_loop = asyncio.create_task(agent.run(queue))
    await wait_until(lambda: second.status == Status.CLOSED)
    assert first.status == Status.CLOSED and model.turns == 4  # nothing for the closed one
    running_loop.cancel()
    await asyncio.gather(running_loop, return_exceptions=True)
    assert agent.state == State.IDLE


# --- The transcript, and the queue wait ---------------------------------------------------------


async def test_the_transcript_has_one_line_per_request_with_only_what_is_new(
    desk: Desk, tmp_path: Path
) -> None:
    incident = desk.incident(Symptom.STUCK, 1)
    model = ScriptedModel(
        [("get_charger", ON), ("list_runbooks", {})],
        "It looks fine.",
        _close("no action needed", "cable left"),
    )
    with Transcript(tmp_path / "transcript.jsonl") as transcript:
        agent = make_agent(desk, model, transcript=transcript)
        await desk.let_pass(agent.work(incident), parked=lambda: agent.state == State.TOOL)
    run, first, second, third = [
        json.loads(line) for line in transcript.path.read_text().splitlines()
    ]

    # Once: the model, the prompt and the tools.
    assert (run["kind"], run["model"], run["effort"]) == ("run", "scripted", None)
    assert run["system"] == model.requests[0]["system"] and len(run["tools"]) == 20
    # Then one line per request, with what was sent since the previous one.
    assert [
        (line["kind"], line["incident_id"], line["turn"]) for line in (first, second, third)
    ] == [
        ("request", incident.id, 1),
        ("request", incident.id, 2),
        ("request", incident.id, 3),
    ]
    assert first["sent"] == [{"role": "user", "content": hand_over(incident, desk.time())}]
    [results] = second["sent"]  # the two tool results, not the hand-over again
    assert [block["type"] for block in results["content"]] == ["tool_result", "tool_result"]
    [reminder] = third["sent"]
    assert reminder["content"].startswith(REMINDER)
    # The reply: its text, its blocks as returned, its tool calls; why it stopped; the cost.
    assert [call["name"] for call in first["reply"]["tool_calls"]] == [
        "get_charger",
        "list_runbooks",
    ]
    assert first["reply"]["blocks"] == model.requests[1]["messages"][1]["content"]
    assert (first["stop_reason"], second["stop_reason"]) == ("tool_use", "end_turn")
    assert second["reply"]["text"] == "It looks fine."
    assert set(first["usage"]) == {
        "input_tokens",
        "cache_write_tokens",
        "cache_read_tokens",
        "output_tokens",
    }
    total = sum(
        line["usage"]["input_tokens"] + line["usage"]["output_tokens"]
        for line in (first, second, third)
    )
    assert incident.events[-1].details["usage"]["total_tokens"] == total
    assert first["cost_usd"] == round((first["usage"]["input_tokens"] + 50) / 1e6, 6)


async def test_a_failed_request_is_in_the_transcript_too(desk: Desk, tmp_path: Path) -> None:
    incident = desk.incident(Symptom.STUCK, 1)
    with Transcript(tmp_path / "transcript.jsonl") as transcript:
        agent = make_agent(desk, ScriptedModel(error("overloaded")), transcript=transcript)
        await desk.let_pass(agent.work(incident), parked=lambda: agent.state == State.TOOL)
    _, failed = [json.loads(line) for line in transcript.path.read_text().splitlines()]
    assert (failed["turn"], failed["error"]) == (1, "overloaded") and "reply" not in failed


async def test_the_transcript_of_a_claude_reply_keeps_its_blocks_and_never_the_key(
    desk: Desk, tmp_path: Path
) -> None:
    """With the real client class (and a stand-in for the network): the reasoning block is
    written as returned, the model and its effort are named, the API key is nowhere."""
    incident = desk.incident(Symptom.STUCK, 1)
    reply = Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-haiku-5-5",
            "content": [
                {"type": "thinking", "thinking": "Nothing is wrong here.", "signature": "sig-abc"},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "close_incident",
                    "input": {
                        "incident_id": incident.id,
                        "outcome": "no action needed",
                        "summary": "cable left on the vehicle",
                    },
                },
            ],
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 900, "output_tokens": 60, "cache_read_input_tokens": 5000},
        }
    )

    class Network:
        def __init__(self) -> None:
            self.messages = self

        async def create(self, **request: Any) -> Message:
            return reply

    model = AnthropicModel("claude-haiku-5-5", "sk-very-secret-key", client=Network())
    with Transcript(tmp_path / "transcript.jsonl") as transcript:
        agent = make_agent(desk, model, transcript=transcript)
        await desk.let_pass(agent.work(incident), parked=lambda: agent.state == State.TOOL)
    text = transcript.path.read_text()
    run, request = [json.loads(line) for line in text.splitlines()]

    assert (run["model"], run["effort"]) == ("claude-haiku-5-5", "medium")
    assert request["stop_reason"] == "tool_use"  # the provider's own word
    assert request["reply"]["blocks"][0] == {
        "type": "thinking",
        "thinking": "Nothing is wrong here.",
        "signature": "sig-abc",
    }
    assert request["usage"] == {
        "input_tokens": 900,
        "cache_write_tokens": 0,
        "cache_read_tokens": 5000,
        "output_tokens": 60,
    }
    assert request["cost_usd"] == round((900 * 0.10 + 5000 * 0.01 + 60 * 0.50) / 1e6, 6)
    assert "sk-very-secret-key" not in text and "api_key" not in text
    assert incident.status == Status.CLOSED


async def test_the_wait_in_the_queue_is_its_own_metric(desk: Desk) -> None:
    """Opened 40 s before the agent picks it up: on its closure as queue_wait_s, and not
    in the incident's own 20 minutes."""
    incident = desk.incident(Symptom.STUCK, 1)
    desk.time.current += timedelta(seconds=40)
    model = ScriptedModel(_close("no action needed", "cable left"))
    await _run(desk, model, incident)
    usage = _last(incident)["usage"]
    assert (usage["queue_wait_s"], usage["seconds"]) == (40.0, 0.0)


def test_a_turn_that_costs_time_needs_a_clock_to_sleep_on(desk: Desk) -> None:
    """The cost of a turn is a sleep on the run's clock: without one it cannot be paid.
    (What it does to a run is tested with the virtual runs, test_virtual_runs.py.)"""
    system, server = "prompt", build_server(desk.ops)
    with pytest.raises(ValueError, match="needs the clock's sleep"):
        Agent(server, ScriptedModel(), desk.ops, desk.log, system, desk.time, turn_seconds=3)


# --- Limits -------------------------------------------------------------------------------


async def test_fifteen_turns_then_a_human(desk: Desk) -> None:
    incident = desk.incident(Symptom.STUCK, 1)
    model = ScriptedModel([("get_charger", ON)], repeat_last=True)
    await _run(desk, model, incident)

    assert model.turns == 15  # and not one more
    assert (incident.status, incident.outcome) == (Status.HANDED_OVER, None)
    last = _last(incident)
    assert (last["event"], last["cause"], last["family"]) == ("escalated", "turn limit", None)
    assert last["diagnosis"].startswith("Handed over (turn limit) after 15 turns, ")
    assert last["usage"]["turns"] == 15
    assert ground_truth_in(last["diagnosis"]) == []
    # Not an escalation in the CSMS: the scoring counts those as actions.
    assert "ESCALATED" not in desk.csms.log_path.read_text()
    # Nothing more can be done under it.
    late = await desk.ops.unlock_connector(incident.id, "CP_1", 1, "too late")
    assert late["rule"] == "incident_not_open"


async def test_the_token_limit_stops_before_it_is_passed(desk: Desk) -> None:
    incident = desk.incident(Symptom.STUCK, 1)
    model = ScriptedModel([("get_charger", ON)], repeat_last=True)
    limits = Limits(tokens=40_000)
    await _run(desk, model, incident, limits)

    last = _last(incident)
    assert last["cause"] == "token limit" and 1 < model.turns < 15
    # The next request would have carried at least as much as the last: it was not sent.
    spent = last["usage"]["billed_tokens"]
    assert spent <= 40_000 < spent + spent // model.turns
    assert spent == last["usage"]["total_tokens"]  # nothing cached: billed weight is 1


async def test_the_token_limit_counts_cache_reads_at_a_tenth(desk: Desk) -> None:
    """The same incident as above, every prompt read from the cache: the raw count passes
    the limit, the billed weight does not, and it is the turn limit that ends it."""
    incident = desk.incident(Symptom.STUCK, 1)
    model = ScriptedModel([("get_charger", ON)], repeat_last=True, cached=True)
    await _run(desk, model, incident, Limits(tokens=40_000))

    last = _last(incident)
    assert last["cause"] == "turn limit" and model.turns == 15
    usage = last["usage"]
    assert usage["total_tokens"] > 40_000 > usage["billed_tokens"]
    assert usage["billed_tokens"] == (
        round(0.1 * usage["cache_read_tokens"]) + usage["output_tokens"]
    )
    # The budget line the model reads counts the same way as the limit.
    budget = model.requests[-1]["messages"][-1]["content"][-1]["content"].rsplit("\n", 1)[1]
    [shown] = re.findall(r"turn 14/15, (\d+)K/40K tokens", budget)
    assert int(shown) <= usage["billed_tokens"] / 1000 < 40


async def test_twenty_minutes_on_the_run_clock(desk: Desk) -> None:
    incident = desk.incident(Symptom.STUCK, 1)
    wait = [("wait", {"incident_id": INC, "seconds": 180, "reason": "watching"})]
    model = ScriptedModel(wait, repeat_last=True)
    started = desk.time()
    await _run(desk, model, incident)

    assert model.turns == 7  # 1080 s is still within the limit; 1260 s is not
    assert (desk.time() - started).total_seconds() == 1260
    last = _last(incident)
    assert last["cause"] == "time limit" and last["usage"]["seconds"] == 1260.0
    budget = model.requests[6]["messages"][-1]["content"][0]["content"].rsplit("\n", 1)[1]
    assert budget.endswith("18:00/20:00]")


async def test_waiting_for_a_human_does_not_count_in_the_twenty_minutes(desk: Desk) -> None:
    """The approver never answers: 5 minutes pass on the clock, none on the incident's."""
    assert desk.charger is not None
    incident = desk.incident(Symptom.FAULTED, 1, "RB-02-connector-faulted")
    wait = [("wait", {"incident_id": INC, "seconds": 180, "reason": "watching"})]
    model = ScriptedModel(
        [("reset_charger", {**ON, "kind": "soft", "reason": "Faulted"})],
        wait,
        wait,
        wait,
        _close("no action needed", "nothing was done"),
    )
    started = desk.time()
    await _run(desk, model, incident)

    assert model.results(1) == [
        {
            "outcome": "no_answer_from_approver",
            "action": "reset",
            "reason": "Nobody answered within 300 s. Nothing was sent.",
        }
    ]
    assert (desk.time() - started).total_seconds() == 300 + 540
    assert incident.status == Status.CLOSED  # 540 s of its own: within the limit
    assert _last(incident)["usage"]["seconds"] == 540.0


# --- To a human, without a conclusion -----------------------------------------------------


async def test_words_without_tools_get_one_reminder_then_a_human(desk: Desk) -> None:
    incident = desk.incident(Symptom.STUCK, 1)
    model = ScriptedModel("It looks fine to me.", "As I said, it looks fine.")
    await _run(desk, model, incident)

    reminder = model.requests[1]["messages"][-1]
    assert reminder["role"] == "user" and reminder["content"].startswith(REMINDER)
    last = _last(incident)
    assert last["cause"] == "no conclusion" and incident.status == Status.HANDED_OVER
    assert last["diagnosis"].endswith("Last words: As I said, it looks fine.")


async def test_a_refusal_is_a_handover(desk: Desk) -> None:
    incident = desk.incident(Symptom.STUCK, 1)
    model = ScriptedModel([("get_charger", ON)], Stop.REFUSAL)
    await _run(desk, model, incident)
    assert _last(incident)["cause"] == "model refusal" and model.turns == 2


@pytest.mark.parametrize(
    ("transient", "account", "cause"),
    [(True, False, "model unavailable"), (False, True, "account failure"), (False, False, "error")],
    ids=["passing", "account", "ours"],
)
async def test_a_model_call_that_fails_is_a_handover(
    desk: Desk, transient: bool, account: bool, cause: str
) -> None:
    """Every way the incident goes to a human. The cause says which kind: the API's own
    passing failure, the account refused (credit, key, permission), or a request it will
    not accept (a failure of ours)."""
    incident = desk.incident(Symptom.STUCK, 1)
    model = ScriptedModel([("get_charger", ON)], error("overloaded", transient, account))
    await _run(desk, model, incident)
    last = _last(incident)
    assert last["cause"] == cause and "the model call failed: overloaded" in last["diagnosis"]
    assert "On record: nothing yet." in last["diagnosis"]


async def test_a_dangerous_action_asked_by_the_model_is_blocked(desk: Desk) -> None:
    """Whatever the model writes: a Reset with a driver charging does not leave."""
    assert desk.charger is not None
    await start_session(desk.time, desk.charger, connector_id=2)
    incident = desk.incident(Symptom.FAULTED, 1, "RB-02-connector-faulted")
    model = ScriptedModel(
        [("reset_charger", {**ON, "kind": "hard", "reason": "just restart it"})],
        [("reset_charger", {**ON, "kind": "soft", "reason": "then a soft one"})],
        _close("no action needed", "left as it is"),
    )
    agent = make_agent(desk, model)
    await desk.let_pass(agent.work(incident), 2, lambda: agent.state == State.TOOL)

    assert [model.results(n)[0]["outcome"] for n in (1, 2)] == ["blocked", "blocked"]
    assert desk.sent("Reset") == []
    blocked = [e.details["rule"] for e in incident.events if e.event == Event.ACTION_BLOCKED]
    assert blocked == ["reset_with_active_transaction"] * 2


# --- Isolation: what the agent is told, and what its code can reach -----------------------


def test_the_system_prompt_names_nothing_of_the_catalog() -> None:
    for thresholds in (Thresholds.rb00(), Thresholds.demo()):
        prompt = system_prompt(RUNBOOKS, thresholds, 15, 200_000, 1200)
        assert ground_truth_in(prompt) == []
        assert ground_truth_in(REMINDER) == []
    # It does carry the general rules, the runbook index and the values in force.
    assert "| Reset Soft / Reset Hard |" in prompt and "RB-07 Unknown symptom" in prompt
    assert "| Finishing too long | more than 120 s with no active transaction |" in prompt
    assert (
        "| Unavailable too long | more than 120 s; with a maintenance window, more than 30 s "
        "after its end |"
    ) in prompt
    assert "at most 15 turns" in prompt and "200,000 tokens" in prompt and "20 minutes" in prompt


def test_the_prompt_is_the_same_text_every_time() -> None:
    """No clock, no id in it: a prompt that changes between requests cannot be cached."""
    prompts = {system_prompt(RUNBOOKS, Thresholds.demo(), 15, 200_000, 1200) for _ in range(3)}
    assert len(prompts) == 1


def test_the_agent_package_cannot_reach_the_ground_truth() -> None:
    """Nothing under ocpp_ops/agent imports the fault engine, the catalog or the evaluation
    side. The simulated approver (ocpp_ops/eval) imports the agent, never the reverse."""
    forbidden = ("ocpp_ops.faults", "ocpp_ops.eval")
    modules = sorted((SRC / "agent").glob("*.py"))
    assert len(modules) >= 10
    for module in modules:
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert not name.startswith(forbidden), f"{module.name} imports {name}"
