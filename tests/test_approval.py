"""Approval: the one interface, the console prompt, the simulated approver and the timeout."""

import asyncio
import random
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

from fakes import wait_until
from ground_truth_guard import ground_truth_in
from ocpp_ops.agent.approval import (
    APPROVAL_TIMEOUT_S,
    Answer,
    ApprovalRequest,
    ConsoleApprover,
    ask,
    describe,
)
from ocpp_ops.eval.approver import SimulatedApprover
from ocpp_ops.faults.catalog import FAULTS, Fault
from ocpp_ops.faults.engine import FaultEngine, Placed
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.virtual_time import ManualTime

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
RESET = ApprovalRequest(
    incident_id="INC-0003",
    action="reset",
    charger_id="CP_1",
    connector_id=None,
    parameters={"type": "Soft"},
    reason="Connector 1 Faulted with ConnectorLockFailure, first time; no transaction active.",
)


def _request(action: str, connector_id: int | None = None, **parameters: Any) -> ApprovalRequest:
    return ApprovalRequest("INC-0001", action, "CP_1", connector_id, parameters, "because")


# --- The console --------------------------------------------------------------------------


class _Terminal:
    """The operator: what they will type, and what they were shown."""

    def __init__(self, *typed: str | None) -> None:
        self._typed = list(typed)
        self.shown: list[str] = []

    async def read_line(self) -> str | None:
        return self._typed.pop(0)


def test_the_prompt_shows_the_action_the_charger_the_connector_and_the_reason() -> None:
    assert describe(RESET) == (
        "Approval needed (INC-0003)\n"
        "  action:    reset (type=Soft)\n"
        "  charger:   CP_1\n"
        "  connector: whole charger\n"
        "  reason:    Connector 1 Faulted with ConnectorLockFailure, first time; no "
        "transaction active."
    )
    on_a_connector = describe(_request("change_availability", 2, in_service=True))
    assert "  action:    change_availability (in_service=True)\n" in on_a_connector
    assert "  connector: 2\n" in on_a_connector
    # The fixed words of the prompt are an operator's, not the simulator's.
    assert ground_truth_in(describe(_request("reset", None))) == []


@pytest.mark.parametrize(
    ("typed", "answer"),
    [
        ("y", Answer.APPROVED),
        (" YES \n", Answer.APPROVED),
        ("n", Answer.DECLINED),
        ("No", Answer.DECLINED),
    ],
)
async def test_y_approves_and_n_declines(typed: str, answer: Answer) -> None:
    terminal = _Terminal(typed)
    approver = ConsoleApprover(terminal.shown.append, terminal.read_line)
    assert await approver.decide(RESET) == answer
    assert terminal.shown == [describe(RESET), "Approve? [y/n] "]
    assert approver.name == "console"


async def test_anything_else_is_asked_again_and_never_read_as_a_yes() -> None:
    terminal = _Terminal("", "ok", "sure", "n")
    approver = ConsoleApprover(terminal.shown.append, terminal.read_line)
    assert await approver.decide(RESET) == Answer.DECLINED
    assert terminal.shown.count("Please answer y or n.") == 3


async def test_a_closed_input_declines() -> None:
    terminal = _Terminal(None)
    approver = ConsoleApprover(terminal.shown.append, terminal.read_line)
    assert await approver.decide(RESET) == Answer.DECLINED
    assert terminal.shown[-1] == "No input: declined."


# --- The timeout --------------------------------------------------------------------------


class _Silent:
    name = "silent"

    def __init__(self) -> None:
        self.cancelled = False

    async def decide(self, request: ApprovalRequest) -> Answer:
        try:
            await asyncio.Event().wait()  # never answers
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("unreachable")


class _Quick:
    name = "quick"

    async def decide(self, request: ApprovalRequest) -> Answer:
        return Answer.APPROVED


async def test_no_answer_within_five_minutes_on_the_run_clock() -> None:
    time = ManualTime()
    approver = _Silent()
    asking = asyncio.create_task(ask(approver, RESET, time.sleep))
    await wait_until(lambda: time.sleeper_count > 0)  # it waits on the injected clock
    assert not asking.done()

    assert time.advance_to_next() == APPROVAL_TIMEOUT_S == 300
    assert await asking == Answer.NO_ANSWER
    assert approver.cancelled  # nobody is left waiting for the operator


async def test_an_answer_in_time_cancels_the_timer() -> None:
    time = ManualTime()
    assert await ask(_Quick(), RESET, time.sleep) == Answer.APPROVED
    await asyncio.sleep(0)
    assert time.next_deadline is None  # no timer left behind


# --- The simulated approver ---------------------------------------------------------------


def _engine(*placed: tuple[str, int | None, Mapping[str, str]]) -> FaultEngine:
    """An engine whose faults are in place and showing, on CP_1."""
    time = ManualTime()
    tag = {"id_tag": "TAG-OK"}
    entries = [
        FaultEntry(
            fault=fault_id,
            charger="CP_1",
            connector=connector_id,
            params={**(tag if "id_tag" in FAULTS[fault_id].required_params else {}), **params},
        )
        for fault_id, connector_id, params in placed
    ]
    engine = FaultEngine(entries, 0, now=time, sleep=time.sleep)
    for one in engine.placed:
        one.injected_at = NOW
        _show(one)
    return engine


def _show(placed: Placed) -> None:
    """Make a latent fault's symptom count as shown, the way its own run would."""
    fault: Any = placed.fault
    spec_id = fault.spec.id
    if spec_id == "B4":
        fault._shown = True
    elif spec_id == "C1":
        fault.orphan, fault._resent = 6, True
    elif spec_id == "C2":
        fault._transaction = type("T", (), {"transaction_id": 9})()
        fault.cause["lost_transaction"] = "9"
    assert placed.fault.symptom_shown


async def _answers(engine: FaultEngine, *requests: ApprovalRequest) -> list[Answer]:
    approver = SimulatedApprover(engine)
    answers = [await approver.decide(request) for request in requests]
    assert approver.asked == list(zip(requests, answers, strict=True))  # all on record
    return answers


SOFT, HARD = _request("reset", type="Soft"), _request("reset", type="Hard")
BACK_2, OUT_2 = (
    _request("change_availability", 2, in_service=True),
    _request("change_availability", 2, in_service=False),
)
CONFIG = _request("change_configuration", key="HeartbeatInterval", value="45")
EVERY_REQUEST = (SOFT, HARD, BACK_2, OUT_2, CONFIG, _request("close_transaction", transaction_id=6))
YES, NO = Answer.APPROVED, Answer.DECLINED


@pytest.mark.parametrize(
    ("placed", "expected"),
    [
        # What the runbook's path needs a human for, and nothing else.
        (("B1", 1, {}), [YES, YES, NO, NO, NO, NO]),  # a Soft Reset, then a Hard one
        (("A4", None, {"recovers": "no"}), [YES, YES, NO, NO, NO, NO]),
        (("B4", 1, {"unlock": "fails"}), [YES, NO, NO, NO, NO, NO]),  # jammed: a Soft Reset
        (("B4", 1, {"unlock": "works"}), [NO, NO, NO, NO, NO, NO]),  # the unlock is enough
        (("B5", 2, {}), [NO, NO, YES, NO, NO, NO]),  # back in service
        (("C5", 2, {}), [NO, NO, NO, YES, NO, NO]),  # out of service
        (("C1", 1, {}), [NO, NO, NO, NO, NO, YES]),  # close the orphan (6)
        (("C2", 1, {}), [NO, NO, NO, NO, NO, NO]),  # the lost one is 9, not 6
        # Fixed without any approval (a value back to the sheet's), or escalated.
        (("A1", None, {}), [NO] * 6),
        (("A2", None, {}), [NO] * 6),
        (("B2", 1, {}), [NO] * 6),
        (("B7", 1, {}), [NO] * 6),
        (("C3", None, {}), [NO] * 6),
        # Nothing wrong: nothing is approved.
        (("N2", 2, {}), [NO] * 6),
        (("N6", 1, {}), [NO] * 6),
    ],
    ids=lambda value: f"{value[0]} {value[2]}" if isinstance(value, tuple) else None,
)
async def test_only_the_expected_path_is_approved(
    placed: tuple[str, int | None, Mapping[str, str]], expected: list[Answer]
) -> None:
    assert await _answers(_engine(placed), *EVERY_REQUEST) == expected


async def test_the_right_transaction_the_right_connector_the_right_charger() -> None:
    assert await _answers(
        _engine(("C2", 1, {})), _request("close_transaction", transaction_id=9)
    ) == [YES]
    b5 = _engine(("B5", 2, {}))
    assert await _answers(b5, _request("change_availability", 1, in_service=True)) == [NO]
    assert await _answers(b5, _request("change_availability", 0, in_service=True)) == [NO]
    elsewhere = ApprovalRequest(
        "INC-1", "change_availability", "CP_2", 2, {"in_service": True}, "x"
    )
    assert await _answers(b5, elsewhere) == [NO]


async def test_nothing_is_approved_before_the_problem_is_there_or_shows() -> None:
    not_yet = _engine(("B1", 1, {}))
    not_yet.placed[0].injected_at = None
    assert await _answers(not_yet, SOFT) == [NO]

    latent = _engine(("B4", 1, {"unlock": "fails"}))
    fault: Any = latent.placed[0].fault
    fault._shown = False  # its session has not ended yet: nothing to see
    assert await _answers(latent, SOFT) == [NO]


def test_every_fault_says_what_it_would_approve_with_plain_values() -> None:
    """The catalog side takes the request as plain values (an action name, a connector, a
    mapping): it does not import the agent."""
    for fault_class in FAULTS.values():
        connector = 1 if fault_class.spec.target.value == "connector" else None
        params = {"id_tag": "T"} if "id_tag" in fault_class.required_params else {}
        fault: Fault = fault_class("CP_1", connector, params, random.Random(0))
        assert fault.approvable("no_such_action", None, {}) is False
