"""The guardrails: one test per rule of the RB-00 table. Each dangerous action is blocked,
with a named rule and a reason in operator words; each allowed path is allowed.

Pure: decide(action, facts). That nothing reaches a charger when an action is blocked is
checked with the tool server, which is the only caller.
"""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S
from ocpp.v16.enums import ResetType

from ground_truth_guard import ground_truth_in
from ocpp_ops.agent.guardrails import (
    NO_RESET_CODES,
    RESET_RUNBOOKS,
    SAFETY_CODES,
    SESSION_STATUSES,
    TEMPERATURE_CODES,
    Action,
    Allowed,
    Blocked,
    Decision,
    DryRun,
    Effect,
    Facts,
    Kind,
    NeedsApproval,
    ResetAnswer,
    ResetDone,
    decide,
    soft_reset_effect,
)
from ocpp_ops.csms.escalation import EscalationFamily
from ocpp_ops.csms.maintenance import MaintenanceWindow
from ocpp_ops.csms.registry import ConfigurationKey

RUNBOOKS = Path(__file__).parent.parent / "docs" / "runbooks"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
AVAILABLE = (S.available, E.no_error)
CONFIG = {
    "HeartbeatInterval": ConfigurationKey(key="HeartbeatInterval", readonly=False, value="86400"),
    "NumberOfConnectors": ConfigurationKey(key="NumberOfConnectors", readonly=True, value="2"),
}
SHEET = {"HeartbeatInterval": "30", "NumberOfConnectors": "2"}


def _facts(**changes: Any) -> Facts:
    """CP_1, two connectors Available, an open incident under RB-02, nothing done yet."""
    base: dict[str, Any] = {
        "now": NOW,
        "incident_charger_id": "CP_1",
        "incident_open": True,
        "runbook": "RB-02",
        "symptom_present": True,
        "connected": True,
        "connectors": {0: AVAILABLE, 1: AVAILABLE, 2: AVAILABLE},
        "sheet": SHEET,
        "configuration": CONFIG,
    }
    return Facts(**(base | changes))


def _blocked(decision: Decision, rule: str) -> Blocked:
    assert isinstance(decision, Blocked), decision
    assert decision.rule == rule
    # Returned to the agent: operator words only.
    text = f"{decision.rule} {decision.reason} {decision.allowed_when or ''}"
    assert ground_truth_in(text) == [], text
    return decision


def _reset(kind: ResetType = ResetType.soft) -> Action:
    return Action(Kind.RESET, "CP_1", reset_type=kind)


def _soft_done(answer: ResetAnswer = ResetAnswer.ACCEPTED, seconds_ago: float = 60) -> ResetDone:
    return ResetDone(ResetType.soft, NOW - timedelta(seconds=seconds_ago), answer)


# --- Scope --------------------------------------------------------------------------------------


def test_an_action_on_another_charger_is_blocked() -> None:
    blocked = _blocked(
        decide(Action(Kind.RESET, "CP_2", reset_type=ResetType.soft), _facts()), "other_charger"
    )
    assert blocked.reason == "This incident is about CP_1: an action on CP_2 is outside it."


@pytest.mark.parametrize("kind", list(Kind))
def test_nothing_is_done_under_an_incident_that_is_not_open(kind: Kind) -> None:
    _blocked(decide(Action(kind, "CP_1"), _facts(incident_open=False)), "incident_not_open")


# --- Escalation ---------------------------------------------------------------------------------


def test_escalation_is_free_with_a_family_and_a_diagnosis() -> None:
    family = EscalationFamily.CONNECTOR_HARDWARE
    action = Action(
        Kind.ESCALATE, "CP_1", connector_id=1, family=family, diagnosis="GroundFailure since 12:00"
    )
    assert decide(action, _facts()) == Allowed()
    for incomplete in (
        Action(Kind.ESCALATE, "CP_1", family=family, diagnosis="   "),
        Action(Kind.ESCALATE, "CP_1", diagnosis="something is wrong"),
    ):
        _blocked(decide(incomplete, _facts()), "escalation_without_diagnosis")


def test_the_same_problem_is_not_escalated_twice() -> None:
    family = EscalationFamily.CONNECTOR_HARDWARE
    action = Action(Kind.ESCALATE, "CP_1", connector_id=1, family=family, diagnosis="again")
    _blocked(decide(action, _facts(escalations=[(family, 1)])), "already_escalated")
    # Another family, or another connector, is another escalation.
    assert decide(action, _facts(escalations=[(EscalationFamily.OTHER, 1)])) == Allowed()
    assert decide(action, _facts(escalations=[(family, 2)])) == Allowed()


# --- ChangeConfiguration ------------------------------------------------------------------------


def _config(value: str = "30", dry_run: bool = False, key: str = "HeartbeatInterval") -> Action:
    return Action(Kind.CHANGE_CONFIGURATION, "CP_1", key=key, value=value, dry_run=dry_run)


def test_configuration_to_the_sheet_s_value_is_automatic_after_a_dry_run() -> None:
    assert decide(_config(dry_run=True), _facts()) == Allowed()  # the dry-run says: no approval
    _blocked(decide(_config(), _facts()), "no_dry_run")
    made = [DryRun("HeartbeatInterval", "30", current="86400")]
    assert decide(_config(), _facts(dry_runs=made)) == Allowed()


def test_a_dry_run_of_another_value_does_not_count() -> None:
    made = [DryRun("HeartbeatInterval", "60", current="86400")]
    _blocked(decide(_config("30"), _facts(dry_runs=made)), "no_dry_run")


def test_a_dry_run_is_stale_once_the_charger_s_value_has_changed() -> None:
    made = [DryRun("HeartbeatInterval", "30", current="3600")]  # it was 3600 then, 86400 now
    blocked = _blocked(decide(_config(), _facts(dry_runs=made)), "stale_dry_run")
    assert blocked.reason == "HeartbeatInterval was 3600 at the dry-run and is 86400 now."


def test_configuration_to_any_other_value_needs_approval() -> None:
    assert decide(_config("45", dry_run=True), _facts()) == NeedsApproval()
    made = [DryRun("HeartbeatInterval", "45", current="86400")]
    assert decide(_config("45"), _facts(dry_runs=made)) == NeedsApproval()


def test_a_read_only_or_unknown_key_is_blocked_at_the_dry_run() -> None:
    read_only = _config("3", dry_run=True, key="NumberOfConnectors")
    _blocked(decide(read_only, _facts()), "read_only_key")
    unknown = _config("1", dry_run=True, key="NoSuchKey")
    _blocked(decide(unknown, _facts()), "unknown_key")


# --- ChangeAvailability -------------------------------------------------------------------------


def _availability(connector_id: int, in_service: bool) -> Action:
    return Action(
        Kind.CHANGE_AVAILABILITY, "CP_1", connector_id=connector_id, in_service=in_service
    )


def _window(connector_id: int | None, start_min: int = -30, end_min: int = 30) -> MaintenanceWindow:
    return MaintenanceWindow(
        charger_id="CP_1",
        connector_id=connector_id,
        start=NOW + timedelta(minutes=start_min),
        end=NOW + timedelta(minutes=end_min),
        note="maintenance visit",
    )


def test_back_in_service_and_out_of_service_both_need_approval() -> None:
    assert decide(_availability(2, in_service=True), _facts()) == NeedsApproval()
    assert decide(_availability(2, in_service=False), _facts()) == NeedsApproval()
    assert decide(_availability(0, in_service=True), _facts()) == NeedsApproval()
    _blocked(decide(_availability(5, in_service=True), _facts()), "unknown_connector")


@pytest.mark.parametrize(
    ("window_on", "action_on"),
    [(2, 2), (None, 2), (None, 0), (2, 0)],
    ids=["its connector", "whole-charger window", "whole charger both", "whole charger undoes it"],
)
def test_nothing_goes_back_in_service_during_a_maintenance_window(
    window_on: int | None, action_on: int
) -> None:
    facts = _facts(windows=[_window(window_on)])
    blocked = _blocked(
        decide(_availability(action_on, in_service=True), facts), "maintenance_window"
    )
    assert "2026-12-01T12:30:00+00:00" in blocked.reason
    # Taking it out of service during the window is not blocked (it asks for approval).
    assert decide(_availability(action_on, in_service=False), facts) == NeedsApproval()


def test_a_window_elsewhere_or_over_does_not_block() -> None:
    other_connector = _facts(windows=[_window(1)])
    assert decide(_availability(2, in_service=True), other_connector) == NeedsApproval()
    ended = _facts(windows=[_window(2, start_min=-90, end_min=-10)])
    assert decide(_availability(2, in_service=True), ended) == NeedsApproval()
    upcoming = _facts(windows=[_window(2, start_min=10, end_min=70)])
    assert decide(_availability(2, in_service=True), upcoming) == NeedsApproval()


# --- UnlockConnector ----------------------------------------------------------------------------


def test_unlock_is_automatic_but_never_during_a_transaction_on_that_connector() -> None:
    unlock = Action(Kind.UNLOCK_CONNECTOR, "CP_1", connector_id=1)
    assert decide(unlock, _facts()) == Allowed()
    # A session on the other connector does not stand in the way.
    assert decide(unlock, _facts(active_transactions={7: 2})) == Allowed()
    blocked = _blocked(
        decide(unlock, _facts(active_transactions={7: 1})), "transaction_on_connector"
    )
    assert blocked.reason == (
        "Transaction 7 is active on connector 1: unlocking would stop a session."
    )
    for nowhere in (0, 9, None):
        there = Action(Kind.UNLOCK_CONNECTOR, "CP_1", connector_id=nowhere)
        _blocked(decide(there, _facts()), "unknown_connector")


# --- Reset --------------------------------------------------------------------------------------


def test_a_reset_needs_approval() -> None:
    assert decide(_reset(), _facts()) == NeedsApproval()


def test_no_reset_with_an_active_transaction_anywhere_on_the_charger() -> None:
    facts = _facts(active_transactions={12: 2})  # a driver on the other connector
    for kind in ResetType:
        blocked = _blocked(decide(_reset(kind), facts), "reset_with_active_transaction")
        assert blocked.reason == (
            "Transaction 12 is active on connector 2: a Reset would interrupt it."
        )


@pytest.mark.parametrize("runbook", ["RB-04", "RB-05", "RB-06", "RB-07", None])
def test_no_reset_under_a_runbook_that_has_none(runbook: str | None) -> None:
    _blocked(decide(_reset(), _facts(runbook=runbook)), "reset_outside_runbook")


@pytest.mark.parametrize("status", sorted(SESSION_STATUSES))
def test_no_reset_while_a_connector_is_in_a_session_the_csms_has_no_transaction_for(
    status: S,
) -> None:
    """A session started offline, or whose StartTransaction has not arrived yet: the
    connector's status is all the CSMS has."""
    facts = _facts(connectors={0: AVAILABLE, 1: AVAILABLE, 2: (status, E.no_error)})
    assert facts.active_transactions == {}
    for kind in ResetType:
        blocked = _blocked(decide(_reset(kind), facts), "reset_with_connector_charging")
        assert blocked.reason.startswith(f"Connector 2 is {status.value}: a session is running")
    # Before and after a session (a cable, no energy), a Reset is still possible: RB-03's
    # Reset is for a connector stuck in Finishing.
    for idle in (S.preparing, S.finishing, S.unavailable):
        waiting = _facts(connectors={0: AVAILABLE, 1: (idle, E.no_error), 2: AVAILABLE})
        assert decide(_reset(), waiting) == NeedsApproval()


def test_no_reset_to_a_charger_that_is_not_connected() -> None:
    for kind in ResetType:
        offline = _facts(connected=False, resets=[_soft_done(ResetAnswer.NO_ANSWER)])
        rule = "reset_already_tried" if kind == ResetType.soft else "reset_charger_not_connected"
        _blocked(decide(_reset(kind), offline), rule)
    blocked = _blocked(decide(_reset(), _facts(connected=False)), "reset_charger_not_connected")
    assert blocked.allowed_when == "the charger is connected again"
    # Rebooting after an accepted Soft Reset: "wait for it" says more than "not connected".
    rebooting = _facts(connected=False, resets=[_soft_done(seconds_ago=5)])
    _blocked(decide(_reset(ResetType.hard), rebooting), "soft_reset_in_progress")
    # Only a Reset: an escalation is made about a charger that is gone.
    gone = Action(
        Kind.ESCALATE, "CP_1", family=EscalationFamily.OTHER, diagnosis="offline since 12:00"
    )
    assert decide(gone, _facts(connected=False)) == Allowed()


@pytest.mark.parametrize("runbook", sorted(RESET_RUNBOOKS))
def test_a_reset_under_a_runbook_that_has_one(runbook: str) -> None:
    assert decide(_reset(), _facts(runbook=runbook)) == NeedsApproval()


@pytest.mark.parametrize("code", sorted(NO_RESET_CODES))
def test_no_reset_while_a_connector_is_faulted_with_a_safety_or_temperature_code(code: E) -> None:
    facts = _facts(connectors={0: AVAILABLE, 1: AVAILABLE, 2: (S.faulted, code)})
    blocked = _blocked(decide(_reset(), facts), "reset_with_safety_code")
    assert f"Connector 2 is Faulted with {code.value}" in blocked.reason


def test_a_software_code_or_a_warning_does_not_block_a_reset() -> None:
    software = {0: AVAILABLE, 1: (S.faulted, E.connector_lock_failure), 2: AVAILABLE}
    assert decide(_reset(), _facts(connectors=software)) == NeedsApproval()
    # A safety code that is no longer Faulted (the last code of a connector now Available).
    cleared = {0: AVAILABLE, 1: (S.available, E.ground_failure), 2: AVAILABLE}
    assert decide(_reset(), _facts(connectors=cleared)) == NeedsApproval()


def test_one_soft_reset_per_incident() -> None:
    blocked = _blocked(decide(_reset(), _facts(resets=[_soft_done()])), "reset_already_tried")
    assert blocked.reason.startswith("A Soft Reset was already sent in this incident.")


def test_a_hard_reset_only_after_a_soft_reset() -> None:
    _blocked(decide(_reset(ResetType.hard), _facts()), "hard_reset_before_soft")


@pytest.mark.parametrize("answer", [ResetAnswer.NO_ANSWER, ResetAnswer.REJECTED])
def test_a_hard_reset_after_a_soft_that_was_not_heard_or_rejected(answer: ResetAnswer) -> None:
    facts = _facts(resets=[_soft_done(answer, seconds_ago=1)])
    assert decide(_reset(ResetType.hard), facts) == NeedsApproval()


def test_a_hard_reset_waits_while_the_soft_reset_is_in_progress() -> None:
    """Accepted 60 s ago, no BootNotification yet: too early to say it had no effect."""
    facts = _facts(resets=[_soft_done(seconds_ago=60)], last_boot=NOW - timedelta(hours=3))
    _blocked(decide(_reset(ResetType.hard), facts), "soft_reset_in_progress")
    # The wait is over and the charger never came back: no effect.
    late = _facts(resets=[_soft_done(seconds_ago=181)], last_boot=NOW - timedelta(hours=3))
    assert decide(_reset(ResetType.hard), late) == NeedsApproval()


def test_a_hard_reset_after_a_reboot_that_changed_nothing() -> None:
    rebooted = NOW - timedelta(seconds=40)
    still_there = _facts(resets=[_soft_done()], last_boot=rebooted, symptom_present=True)
    assert decide(_reset(ResetType.hard), still_there) == NeedsApproval()
    gone = _facts(resets=[_soft_done()], last_boot=rebooted, symptom_present=False)
    _blocked(decide(_reset(ResetType.hard), gone), "soft_reset_worked")


def test_one_hard_reset_per_incident() -> None:
    done = [
        _soft_done(ResetAnswer.NO_ANSWER, seconds_ago=120),
        ResetDone(ResetType.hard, NOW - timedelta(seconds=60), ResetAnswer.NO_ANSWER),
    ]
    for kind in ResetType:
        _blocked(decide(_reset(kind), _facts(resets=done)), "reset_already_tried")


def test_what_without_effect_means() -> None:
    facts = _facts(last_boot=NOW - timedelta(hours=1))
    assert soft_reset_effect(_soft_done(ResetAnswer.NO_ANSWER), facts) == Effect.NONE
    assert soft_reset_effect(_soft_done(seconds_ago=30), facts) == Effect.PENDING
    assert soft_reset_effect(_soft_done(seconds_ago=180), facts) == Effect.PENDING
    assert soft_reset_effect(_soft_done(seconds_ago=180.5), facts) == Effect.NONE


# --- Closing a transaction in the CSMS ------------------------------------------------------------


def test_closing_a_transaction_needs_approval_and_an_active_transaction() -> None:
    close = Action(Kind.CLOSE_TRANSACTION, "CP_1", transaction_id=7)
    assert decide(close, _facts(active_transactions={7: 1})) == NeedsApproval()
    _blocked(decide(close, _facts(active_transactions={8: 1})), "unknown_transaction")
    _blocked(decide(close, _facts()), "unknown_transaction")


# --- The runbooks and the code are one table ----------------------------------------------------


def _runbook(prefix: str) -> str:
    [path] = RUNBOOKS.glob(f"{prefix}-*.md")
    return path.read_text(encoding="utf-8")


def test_the_reset_runbooks_are_those_with_a_reset_among_their_actions() -> None:
    """A numbered step that says "Reset Soft": RB-01, RB-02 and RB-03, and no other."""
    with_a_reset = {
        path.name[:5]
        for path in RUNBOOKS.glob("RB-*.md")
        if re.search(r"^\d+\. .*Reset Soft", path.read_text(encoding="utf-8"), re.MULTILINE)
    }
    assert with_a_reset == RESET_RUNBOOKS
    [reset_row] = re.findall(r"^\| Reset Soft / Reset Hard \|.*$", _runbook("RB-00"), re.MULTILINE)
    for runbook in RESET_RUNBOOKS:
        assert runbook in reset_row
    assert "safety-related or temperature code" in reset_row
    for status in SESSION_STATUSES:
        assert status.value in reset_row
    assert "not connected" in reset_row


def test_the_codes_that_forbid_a_reset_are_rb_02_s_lists() -> None:
    text = _runbook("RB-02")
    [safety] = re.findall(r"\*\*Safety-related:\*\* ([^.]+)\.", text)
    [temperature] = re.findall(r"\*\*Temperature:\*\* (\w+)\.", text)
    assert {code.value for code in SAFETY_CODES} == set(re.split(r",\s*", " ".join(safety.split())))
    assert {code.value for code in TEMPERATURE_CODES} == {temperature}


def test_every_row_of_the_guardrail_table_has_its_rule() -> None:
    """The table's actions, as the general runbook lists them. A new row there needs a rule
    here (and a test above)."""
    table = _runbook("RB-00").split("## Guardrails")[1].split("## Default thresholds")[0]
    rows = [line.split("|")[1].strip() for line in table.splitlines() if line.startswith("| ")]
    assert rows[1:] == [  # after the header
        "Any read (fleet status, message log, GetConfiguration, standard sheet, maintenance "
        "schedule, incident history)",
        "Escalate to a technician",
        "ChangeConfiguration to the standard sheet's value",
        "ChangeConfiguration to any other value",
        "ChangeAvailability Operative",
        "ChangeAvailability Inoperative",
        "UnlockConnector",
        "Reset Soft / Reset Hard",
        "Close a transaction in the CSMS (reconciliation)",
        "Reset count",
    ]
