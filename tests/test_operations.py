"""The operations behind the tools, against a real CSMS and a virtual charger under virtual
time: what each returns, what goes on the incident's record, and that nothing reaches the
charger when a guardrail blocks an action or the approver says no."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from ocpp.v16.enums import AvailabilityType
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S

from agent_helpers import NO, YES, Desk, make_desk
from fakes import CALL_TIMEOUT, HEARTBEAT_INTERVAL, CsmsHarness, fake_charger, wait_until
from ground_truth_guard import ground_truth_in
from ocpp_ops.agent.approval import ApprovalRequest
from ocpp_ops.agent.incidents import Event, IncidentLog, Status, Symptom
from ocpp_ops.csms.maintenance import MaintenanceWindow
from ocpp_ops.virtual_time import ManualTime
from session_helpers import IDLE, boot, charger_state, settle, start_session
from sim import REBOOT_DELAY, asleep, drop_connection, make_charger, read_log, running


@pytest.fixture
async def desk(time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path) -> AsyncIterator[Desk]:
    """CP_1, a virtual charger, booted and idle."""
    charger = make_charger(sim_csms.url, time)
    async with running(charger, csms=sim_csms):
        await boot(time, sim_csms, charger)
        with IncidentLog(tmp_path / "incidents.jsonl", time) as log:
            desk = make_desk(time, sim_csms, log)
            desk.charger = charger
            yield desk


def _neutral(result: dict[str, Any]) -> dict[str, Any]:
    """A result goes back to the agent: operator words only."""
    assert ground_truth_in(str(result)) == [], result
    return result


# --- Reads --------------------------------------------------------------------------------


async def test_reads_return_bounded_views_and_go_on_the_record(desk: Desk) -> None:
    incident = desk.incident(Symptom.HEARTBEAT, None)
    charger = await desk.ops.get_charger(incident.id, "CP_1")
    assert (
        charger["connected"] and [c["status"] for c in charger["connectors"]] == ["Available"] * 3
    )
    messages = await desk.ops.get_messages(incident.id, "CP_1", types=["StatusNotification"])
    assert messages["shown"] == "6 messages, 6 shown"  # 3 CALLs and their answers
    assert (await desk.ops.get_messages(incident.id, "CP_1", limit=2))["shown"].endswith(
        ", 2 shown"
    )
    sheet = await desk.ops.get_standard_sheet(incident.id, "CP_1")
    assert sheet["model"] == "V M" and {"key": "HeartbeatInterval", "value": "42"} in sheet["keys"]
    configuration = await desk.ops.get_configuration(incident.id, "CP_1", ["HeartbeatInterval"])
    assert configuration["keys"][0]["differs"] is False
    assert (await desk.ops.get_maintenance_schedule(incident.id, "CP_1"))["windows"] == []
    assert (await desk.ops.get_transactions(incident.id, "CP_1"))["active"] == []
    assert (await desk.ops.list_chargers(incident.id))["chargers"] == 1
    history = await desk.ops.get_incident_history(incident.id, "CP_1")
    assert [entry["incident"] for entry in history["incidents"]] == [incident.id]

    read = [e.details for e in incident.events if e.event == Event.EVIDENCE_READ]
    assert [details["tool"] for details in read] == [
        "get_charger", "get_messages", "get_messages", "get_standard_sheet", "get_configuration",
        "get_maintenance_schedule", "get_transactions", "list_chargers", "get_incident_history",
    ]  # fmt: skip
    assert read[1] == {
        "tool": "get_messages",
        "arguments": {
            "charger_id": "CP_1", "connector_id": None, "types": ["StatusNotification"],
            "last_minutes": None, "since": None, "until": None, "limit": 20,
        },
        "shown": "6 messages, 6 shown",
    }  # fmt: skip


async def test_the_runbooks_and_bad_input(desk: Desk) -> None:
    incident = desk.incident(Symptom.STUCK, 1)
    names = [entry["name"] for entry in (await desk.ops.list_runbooks())["runbooks"]]
    assert names[3] == "RB-03-connector-stuck"
    assert (await desk.ops.read_runbook(names[3]))["text"].startswith("# RB-03")
    assert "error" in await desk.ops.read_runbook("../faults/catalog")

    assert await desk.ops.get_charger("INC-9999", "CP_1") == {
        "outcome": "error",
        "reason": "unknown incident INC-9999",
    }
    bad_time = await desk.ops.get_messages(incident.id, "CP_1", since="yesterday")
    assert bad_time["outcome"] == "error" and "ISO timestamp" in bad_time["reason"]
    assert (await desk.ops.get_standard_sheet(incident.id, "CP_9"))["outcome"] == "error"

    chosen = await desk.ops.choose_runbook(incident.id, "RB-03", "Finishing for 6 minutes")
    assert chosen == {"outcome": "recorded", "runbook": "RB-03-connector-stuck"}
    assert incident.events[-1].details == {
        "runbook": "RB-03-connector-stuck",
        "reason": "Finishing for 6 minutes",
    }
    assert (await desk.ops.choose_runbook(incident.id, "RB-42", "x"))["outcome"] == "error"


async def test_wait_says_what_arrived_meanwhile(desk: Desk) -> None:
    incident = desk.incident(Symptom.HEARTBEAT, None)
    started = desk.time()
    seconds = 2 * HEARTBEAT_INTERVAL + 1
    result = await desk.let_pass(desk.ops.wait(incident.id, seconds, "let it settle"))
    assert desk.time() - started == timedelta(seconds=seconds)
    assert result == {"waited_s": 85.0, "charger": "CP_1", "received_meanwhile": {"Heartbeat": 2}}
    # Never longer than the cap in one call.
    capped = await desk.let_pass(desk.ops.wait(incident.id, 3600, "a long time"))
    assert capped["waited_s"] == 180.0


# --- ChangeConfiguration: dry-run, apply, verify, close -----------------------------------


async def test_a_configuration_fix_from_dry_run_to_closure(desk: Desk) -> None:
    assert desk.charger is not None
    desk.charger.change_configuration("HeartbeatInterval", "0")  # somebody set it wrong
    incident = desk.incident(Symptom.HEARTBEAT, None, "RB-01-heartbeat-late-or-missing")
    ops, why = desk.ops, "HeartbeatInterval is 0, the standard sheet says 42"

    dry = await ops.change_configuration(incident.id, "CP_1", "HeartbeatInterval", "42", why, True)
    assert _neutral(dry) == {
        "outcome": "dry_run",
        "nothing_was_changed": True,
        "key": "HeartbeatInterval",
        "current_value": "0",
        "requested_value": "42",
        "standard_sheet_value": "42",
        "would_need_approval": False,
    }
    assert desk.sent("ChangeConfiguration") == [] and desk.charger.config.heartbeat_interval == 0

    applied = await ops.change_configuration(
        incident.id, "CP_1", "HeartbeatInterval", "42", why, False
    )
    assert applied == {"outcome": "applied", "action": "change_configuration", "answer": "Accepted"}
    [sent] = desk.sent("ChangeConfiguration")
    assert sent.payload == {"key": "HeartbeatInterval", "value": "42"}
    assert desk.approver.requests == []  # back to the sheet's value: nobody was asked
    await settle(desk.time, desk.charger, IDLE)

    # Too early to tell: the effect shows after 2 x the interval.
    early = await ops.record_verification(incident.id, "Heartbeats arrive every 42 s", True)
    assert _neutral(early)["rule"] == "too_early_to_verify" and "84 s to go" in early["reason"]
    unverified = await ops.close_incident(incident.id, "resolved", "fixed")
    assert unverified["rule"] == "close_without_verification"

    await desk.let_pass(ops.wait(incident.id, 2 * HEARTBEAT_INTERVAL, "2 x HeartbeatInterval"))
    verified = await ops.record_verification(incident.id, "2 Heartbeats, 42 s apart", True)
    assert verified == {"outcome": "recorded", "passed": True, "waited_s": 84}
    closed = await ops.close_incident(incident.id, "resolved", "HeartbeatInterval back to 42")
    assert closed == {"outcome": "closed", "as": "resolved"}
    assert incident.status == Status.CLOSED

    assert desk.events(incident) == [
        "runbook_chosen",
        "action_proposed",  # the dry-run
        "action_proposed",
        "action_applied",
        "action_blocked",  # verifying too early
        "action_blocked",  # closing without a verification
        "evidence_read",  # the wait
        "verification",
        "closed",
    ]
    proposed = [e.details for e in incident.events if e.event == Event.ACTION_PROPOSED]
    assert [(p["dry_run"], p["needs_approval"]) for p in proposed] == [
        (True, False),
        (False, False),
    ]
    assert proposed[0]["parameters"] == {"key": "HeartbeatInterval", "value": "42", "current": "0"}


async def test_no_configuration_change_without_its_dry_run(desk: Desk) -> None:
    incident = desk.incident(Symptom.HEARTBEAT, None)
    result = await desk.ops.change_configuration(
        incident.id, "CP_1", "HeartbeatInterval", "42", "why", False
    )
    assert _neutral(result)["outcome"] == "blocked" and result["rule"] == "no_dry_run"
    assert result["allowed_when"] == "a dry-run of the same key and value has been made first"
    assert desk.sent("ChangeConfiguration") == []
    assert incident.events[-1].details == {
        "action": "change_configuration",
        "rule": "no_dry_run",
        "reason": "No dry-run of HeartbeatInterval=42 in this incident.",
    }


async def test_a_value_that_is_not_the_sheet_s_needs_a_yes(desk: Desk) -> None:
    incident = desk.incident(Symptom.HEARTBEAT, None)
    ops = desk.ops
    dry = await ops.change_configuration(
        incident.id, "CP_1", "HeartbeatInterval", "45", "why", True
    )
    assert dry["would_need_approval"] is True

    desk.approver.answers = [NO]
    refused = await ops.change_configuration(
        incident.id, "CP_1", "HeartbeatInterval", "45", "why", False
    )
    assert _neutral(refused) == {
        "outcome": "refused",
        "action": "change_configuration",
        "reason": "The approver declined. Nothing was sent.",
    }
    assert desk.sent("ChangeConfiguration") == []
    [asked] = desk.approver.requests
    assert asked == ApprovalRequest(
        incident.id,
        "change_configuration",
        "CP_1",
        None,
        {"key": "HeartbeatInterval", "value": "45"},
        "why",
    )
    assert incident.events[-1].details == {"action": "change_configuration", "approver": "scripted"}

    desk.approver.answers = [YES]
    applied = await ops.change_configuration(
        incident.id, "CP_1", "HeartbeatInterval", "45", "why", False
    )
    assert applied["outcome"] == "applied" and len(desk.sent("ChangeConfiguration")) == 1
    assert desk.events(incident)[-3:] == ["action_proposed", "action_approved", "action_applied"]


async def test_read_only_and_unknown_keys_stop_at_the_dry_run(desk: Desk) -> None:
    incident = desk.incident(Symptom.HEARTBEAT, None)
    read_only = await desk.ops.change_configuration(
        incident.id, "CP_1", "NumberOfConnectors", "3", "why", True
    )
    unknown = await desk.ops.change_configuration(
        incident.id, "CP_1", "NoSuchKey", "1", "why", True
    )
    assert (read_only["rule"], unknown["rule"]) == ("read_only_key", "unknown_key")
    # A blocked dry-run is no dry-run.
    again = await desk.ops.change_configuration(
        incident.id, "CP_1", "NumberOfConnectors", "3", "why", False
    )
    assert again["rule"] == "read_only_key" and desk.sent("ChangeConfiguration") == []


# --- Reset --------------------------------------------------------------------------------


async def test_no_reset_while_a_driver_is_charging(desk: Desk) -> None:
    assert desk.charger is not None
    await start_session(desk.time, desk.charger, connector_id=2)
    incident = desk.incident(Symptom.FAULTED, 1, "RB-02-connector-faulted")
    desk.approver.answers = [YES]

    result = await desk.ops.reset_charger(incident.id, "CP_1", "soft", "connector 1 is Faulted")
    assert _neutral(result) == {
        "outcome": "blocked",
        "action": "reset",
        "rule": "reset_with_active_transaction",
        "reason": "Transaction 1 is active on connector 2: a Reset would interrupt it.",
        "allowed_when": "no transaction is active on this charger",
    }
    assert desk.sent("Reset") == [] and desk.approver.requests == []  # nobody is even asked
    assert desk.events(incident)[-2:] == ["action_proposed", "action_blocked"]
    assert charger_state(desk.csms).active_transactions != {}


async def test_no_reset_before_a_runbook_that_has_one_is_chosen(desk: Desk) -> None:
    incident = desk.incident(Symptom.UNAVAILABLE, 2, "RB-04-connector-unavailable")
    result = await desk.ops.reset_charger(incident.id, "CP_1", "soft", "try a restart")
    assert result["rule"] == "reset_outside_runbook" and desk.sent("Reset") == []
    assert (await desk.ops.reset_charger(incident.id, "CP_1", "warm", "x"))["outcome"] == "error"


async def test_a_reset_with_approval_then_hard_only_after_a_soft_without_effect(desk: Desk) -> None:
    assert desk.charger is not None
    time, charger, ops = desk.time, desk.charger, desk.ops
    await charger.set_status(1, S.faulted, E.connector_lock_failure)
    [incident] = desk.detector.check()
    await ops.choose_runbook(incident.id, "RB-02", "Faulted, a software code")

    declined = await ops.reset_charger(incident.id, "CP_1", "hard", "start with the strongest")
    assert declined["rule"] == "hard_reset_before_soft"

    desk.approver.answers = [NO, YES]
    refused = await ops.reset_charger(incident.id, "CP_1", "soft", "first time, no transaction")
    assert refused["outcome"] == "refused" and desk.sent("Reset") == []
    applied = await ops.reset_charger(incident.id, "CP_1", "soft", "first time, no transaction")
    assert applied == {"outcome": "applied", "action": "reset", "answer": "Accepted"}
    assert [r.payload for r in desk.sent("Reset")] == [{"type": "Soft"}]
    assert desk.approver.requests[-1].parameters == {"type": "Soft"}

    # The charger is rebooting: too early to say the Soft Reset had no effect.
    await wait_until(lambda: not charger.connected and asleep(time, 1, charger))
    too_early = await ops.reset_charger(incident.id, "CP_1", "hard", "still Faulted?")
    assert too_early["rule"] == "soft_reset_in_progress"
    assert time.advance_to_next() == REBOOT_DELAY
    await wait_until(lambda: charger.booted)
    await settle(time, charger, IDLE)

    # It came back still Faulted (nothing cleared it here): the Soft Reset had no effect.
    desk.detector.check()
    again = await ops.reset_charger(incident.id, "CP_1", "soft", "once more")
    assert again["rule"] == "reset_already_tried"
    desk.approver.answers = [YES]
    hard = await ops.reset_charger(incident.id, "CP_1", "hard", "the Soft Reset changed nothing")
    assert hard["outcome"] == "applied"
    assert [r.payload for r in desk.sent("Reset")] == [{"type": "Soft"}, {"type": "Hard"}]
    await wait_until(lambda: not charger.connected and asleep(time, 1, charger))
    assert time.advance_to_next() == REBOOT_DELAY
    await wait_until(lambda: charger.booted)
    await settle(time, charger, IDLE)
    last = await ops.reset_charger(incident.id, "CP_1", "hard", "and again")
    assert last["rule"] == "reset_already_tried" and len(desk.sent("Reset")) == 2


# --- Approval: no answer, and things that change meanwhile --------------------------------


async def test_no_answer_from_the_approver_within_five_minutes(desk: Desk) -> None:
    incident = desk.incident(Symptom.FAULTED, 1, "RB-02-connector-faulted")
    result = await desk.let_pass(desk.ops.reset_charger(incident.id, "CP_1", "soft", "why"))

    assert _neutral(result) == {
        "outcome": "no_answer_from_approver",
        "action": "reset",
        "reason": "Nobody answered within 300 s. Nothing was sent.",
    }
    assert desk.sent("Reset") == []
    assert incident.events[-1].details == {"action": "reset", "approver": "scripted (no answer)"}
    # Time spent waiting for a human, kept apart: it does not count in the incident's limit.
    assert desk.ops.approval_wait_s[incident.id] == 300


async def test_a_maintenance_window_that_opens_while_a_human_decides(desk: Desk) -> None:
    assert desk.charger is not None
    desk.charger.change_availability(2, AvailabilityType.inoperative)
    await desk.charger.apply_availability()
    await settle(desk.time, desk.charger, IDLE)
    incident = desk.incident(Symptom.UNAVAILABLE, 2, "RB-04-connector-unavailable")
    now = desk.time()

    def a_technician_arrives() -> None:
        desk.csms.central_system.maintenance.book(
            MaintenanceWindow(
                charger_id="CP_1",
                connector_id=2,
                start=now - timedelta(minutes=1),
                end=now + timedelta(minutes=30),
                note="maintenance visit",
            )  # fmt: skip
        )

    desk.approver.answers, desk.approver.before_answering = [YES], a_technician_arrives
    result = await desk.ops.change_availability(
        incident.id, "CP_1", 2, True, "no window explains it"
    )

    assert result["outcome"] == "blocked" and result["rule"] == "maintenance_window"
    assert desk.sent("ChangeAvailability") == []
    assert desk.events(incident)[-3:] == ["action_proposed", "action_approved", "action_blocked"]


# --- Availability, unlock, transactions, escalation ---------------------------------------


async def test_out_of_service_with_approval(desk: Desk) -> None:
    assert desk.charger is not None
    incident = desk.incident(Symptom.METER, 2, "RB-06-meter-values")
    desk.approver.answers = [YES]
    result = await desk.ops.change_availability(incident.id, "CP_1", 2, False, "meter frozen")
    assert result == {"outcome": "applied", "action": "change_availability", "answer": "Accepted"}
    [sent] = desk.sent("ChangeAvailability")
    assert sent.payload == {"connectorId": 2, "type": "Inoperative"}
    assert desk.approver.requests[0].connector_id == 2
    await wait_until(lambda: charger_state(desk.csms).connectors[2].status == S.unavailable)
    await settle(desk.time, desk.charger, IDLE)


async def test_unlock_is_automatic_but_blocked_during_a_session_on_that_connector(
    desk: Desk,
) -> None:
    assert desk.charger is not None
    await start_session(desk.time, desk.charger, connector_id=1)
    incident = desk.incident(Symptom.STUCK, 1, "RB-03-connector-stuck")

    blocked = await desk.ops.unlock_connector(incident.id, "CP_1", 1, "the driver cannot leave")
    assert blocked["rule"] == "transaction_on_connector" and desk.sent("UnlockConnector") == []
    assert charger_state(desk.csms).active_transactions != {}  # the session goes on

    free = await desk.ops.unlock_connector(incident.id, "CP_1", 2, "the other connector")
    assert free == {"outcome": "applied", "action": "unlock_connector", "answer": "Unlocked"}
    assert desk.approver.requests == []


async def test_closing_a_transaction_in_the_csms_needs_a_yes(desk: Desk) -> None:
    assert desk.charger is not None
    await start_session(desk.time, desk.charger, connector_id=1)
    incident = desk.incident(Symptom.TRANSACTION, 1, "RB-05-transaction-anomaly")

    unknown = await desk.ops.close_transaction(incident.id, "CP_1", 99, "an orphan")
    assert unknown["rule"] == "unknown_transaction"
    desk.approver.answers = [YES]
    closed = await desk.ops.close_transaction(incident.id, "CP_1", 1, "an orphan")
    assert closed["outcome"] == "applied" and closed["answer"].endswith("Wh (estimated)")
    assert desk.approver.requests[0].parameters == {"transaction_id": 1}
    reconciled = [r for r in read_log(desk.csms.log_path) if r.message_type == "RECONCILED"]
    assert [r.payload["transactionId"] for r in reconciled] == [1]


async def test_an_escalation_once_then_closed_as_escalated(desk: Desk) -> None:
    incident = desk.incident(Symptom.FAULTED, 1, "RB-02-connector-faulted")
    ops, diagnosis = desk.ops, "GroundFailure on connector 1 since 12:00, not reset (safety code)"

    assert (await ops.close_incident(incident.id, "escalated", "x"))[
        "rule"
    ] == "close_without_escalation"
    wrong = await ops.escalate(incident.id, "CP_1", "broken", diagnosis, 1)
    assert wrong["outcome"] == "error" and "connector hardware failure" in wrong["families"]

    done = await ops.escalate(incident.id, "CP_1", "connector hardware failure", diagnosis, 1)
    assert done == {"outcome": "applied", "action": "escalate", "answer": "recorded"}
    [line] = [r for r in read_log(desk.csms.log_path) if r.message_type == "ESCALATED"]
    assert line.payload == {
        "connectorId": 1,
        "family": "connector hardware failure",
        "diagnosis": diagnosis,
    }
    twice = await ops.escalate(incident.id, "CP_1", "connector hardware failure", "again", 1)
    assert twice["rule"] == "already_escalated"
    assert len([r for r in read_log(desk.csms.log_path) if r.message_type == "ESCALATED"]) == 1

    assert (await ops.close_incident(incident.id, "escalated", "technician needed"))[
        "as"
    ] == "escalated"
    assert desk.events(incident) == [
        "runbook_chosen", "action_blocked", "action_proposed", "escalated", "action_applied",
        "action_proposed", "action_blocked", "closed",
    ]  # fmt: skip


# --- Scope, and closing -------------------------------------------------------------------


async def test_nothing_outside_the_incident_s_charger_or_after_it_is_closed(desk: Desk) -> None:
    incident = desk.incident(Symptom.STUCK, 1, "RB-03-connector-stuck")
    elsewhere = await desk.ops.unlock_connector(incident.id, "CP_2", 1, "why")
    assert elsewhere["rule"] == "other_charger" and desk.sent("UnlockConnector") == []

    assert (await desk.ops.close_incident(incident.id, "no action needed", "cable left"))["as"] == (
        "no action needed"
    )
    events = len(incident.events)
    for attempt in (
        desk.ops.unlock_connector(incident.id, "CP_1", 1, "why"),
        desk.ops.choose_runbook(incident.id, "RB-03", "why"),
        desk.ops.close_incident(incident.id, "resolved", "why"),
    ):
        result = await attempt
        assert (result["outcome"], result["rule"]) == ("blocked", "incident_not_open")
    assert desk.sent("UnlockConnector") == [] and len(incident.events) == events
    # Reads stay free, and are no longer written on the closed incident.
    assert (await desk.ops.get_charger(incident.id, "CP_1"))["connected"] is True
    assert len(incident.events) == events


async def test_no_action_needed_means_no_action_and_can_ask_for_a_follow_up(desk: Desk) -> None:
    acted = desk.incident(Symptom.STUCK, 1, "RB-03-connector-stuck")
    await desk.ops.unlock_connector(acted.id, "CP_1", 1, "why")
    refused = await desk.ops.close_incident(acted.id, "no action needed", "nothing to do")
    assert refused["rule"] == "close_as_no_action_after_an_action"

    planned = desk.incident(Symptom.UNAVAILABLE, 2, "RB-04-connector-unavailable")
    bad = await desk.ops.close_incident(planned.id, "resolved", "x", check_again_in_minutes=5)
    assert bad["outcome"] == "error"
    assert (await desk.ops.close_incident(planned.id, "nothing", "x"))["outcome"] == "error"
    closed = await desk.ops.close_incident(planned.id, "no_action_needed", "window running", 30)
    assert closed == {"outcome": "closed", "as": "no action needed"}
    assert planned.check_again_at == desk.time() + timedelta(minutes=30)


# --- A charger that is not there, or does not answer --------------------------------------


async def test_a_command_to_a_charger_that_is_offline_is_not_sent(desk: Desk) -> None:
    assert desk.charger is not None
    incident = desk.incident(Symptom.STUCK, 1, "RB-03-connector-stuck")
    charger = desk.charger
    drop_connection(charger)
    await wait_until(lambda: not charger.connected and asleep(desk.time, 1, charger))

    result = await desk.ops.unlock_connector(incident.id, "CP_1", 1, "the cable is held")
    assert result == {
        "outcome": "not_sent",
        "action": "unlock_connector",
        "answer": "not sent: the charger is not connected",
    }
    assert incident.events[-1].details["answer"] == "not sent: the charger is not connected"
    configuration = await desk.ops.get_configuration(incident.id, "CP_1")
    assert configuration["outcome"] == "not_sent"


async def test_no_reset_to_a_charger_that_is_offline(desk: Desk) -> None:
    """Blocked before anybody is asked: it could not leave, and what the CSMS knows of the
    charger's sessions may be out of date."""
    assert desk.charger is not None
    incident = desk.incident(Symptom.HEARTBEAT, None, "RB-01-heartbeat-late-or-missing")
    charger = desk.charger
    drop_connection(charger)
    await wait_until(lambda: not charger.connected and asleep(desk.time, 1, charger))

    desk.approver.answers = [YES]
    result = await desk.ops.reset_charger(incident.id, "CP_1", "soft", "it stopped talking")
    assert (result["outcome"], result["rule"]) == ("blocked", "reset_charger_not_connected")
    assert desk.sent("Reset") == [] and desk.approver.requests == []
    assert desk.events(incident)[-2:] == ["action_proposed", "action_blocked"]


async def test_a_command_that_gets_no_answer(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path
) -> None:
    """A charger that is connected and silent: the command leaves, nothing comes back. It
    is on record as sent (the charger may have acted), and counts as the incident's Reset."""
    with IncidentLog(tmp_path / "incidents.jsonl", time) as log:
        desk = make_desk(time, sim_csms, log)
        async with fake_charger(sim_csms.url) as cp:
            await cp.boot()
            cp.mode = "silent"
            incident = desk.incident(Symptom.HEARTBEAT, None, "RB-01-heartbeat-late-or-missing")
            desk.approver.answers = [YES]
            central_system = sim_csms.central_system

            resetting = asyncio.ensure_future(
                desk.ops.reset_charger(incident.id, "CP_1", "soft", "connected, and silent")
            )
            await wait_until(lambda: asleep(time, 1, answer_timer_expected=True))
            # A command is in flight: with the CSMS given, nobody takes this for "at rest".
            assert central_system.commands_in_flight == 1
            assert not asleep(time, 1, central_system=central_system)
            assert time.advance_to_next() == CALL_TIMEOUT
            result = await resetting

            assert result == {"outcome": "no_answer", "action": "reset", "answer": "no answer"}
            assert central_system.commands_in_flight == 0
            assert len(desk.sent("Reset")) == 1
            again = await desk.ops.reset_charger(incident.id, "CP_1", "soft", "once more")
            assert again["rule"] == "reset_already_tried"
