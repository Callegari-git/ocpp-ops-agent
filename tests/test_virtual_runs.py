"""Whole runs on virtual time (eval/idle_loop.py, eval/rest.py, eval/world.py): time moves
when the event loop is idle and nothing is in flight, so a run is the same whatever the
machine's speed.

The two proofs asked of this design (ROADMAP, week 4, step 3):
- the same seed gives byte-identical logs for a run without a model;
- a scripted model that takes random amounts of *real* time gives the same logs.
Each runs twice here. For the proof itself: OCPP_OPS_PROOF_RUNS=20, on each Python.
"""

import asyncio
import json
import os
import random
import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import ocpp.charge_point
import pytest

from fake_model import ScriptedModel, Step
from fakes import ACCEPTED_TAG, HEARTBEAT_INTERVAL, TEST_AUTHORIZATION
from ocpp_ops.agent.incidents import Event, fold, read_incident_log
from ocpp_ops.agent.loop import Agent, State
from ocpp_ops.agent.model import ModelTurn, ToolSpec, Usage
from ocpp_ops.agent.operations import Operations
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.charger.charger import LinkState, VirtualCharger
from ocpp_ops.csms.central_system import CentralSystem
from ocpp_ops.eval.idle_loop import StuckError, VirtualRun, run_virtual
from ocpp_ops.eval.rest import Rest, agent_at_rest, command_at_rest, script_at_rest
from ocpp_ops.eval.world import INCIDENT_LOG, MESSAGE_LOG, TRANSCRIPT, virtual_world
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.fleet.config import ChargerTemplate, Fleet, MinMax
from ocpp_ops.fleet.config import Usage as Drivers
from ocpp_ops.level1.script import Level1
from ocpp_ops.virtual_time import ManualTime

RUNS = int(os.environ.get("OCPP_OPS_PROOF_RUNS", "2"))
RUNBOOKS = Path(__file__).parent.parent / "docs" / "runbooks"


# --- The driver alone ---------------------------------------------------------------------


def test_time_passes_one_sleep_at_a_time_up_to_the_moment_asked() -> None:
    async def main(run: VirtualRun) -> list[tuple[str, float]]:
        time, start, woken = run.time, run.time(), []

        async def sleeper(name: str, seconds: float) -> None:
            await time.sleep(seconds)
            woken.append((name, (time() - start).total_seconds()))

        tasks = [
            asyncio.create_task(sleeper(name, seconds))
            for name, seconds in [("b", 20), ("a", 10), ("later", 100)]
        ]
        await run.run_for(60)
        assert time() == start + timedelta(seconds=60)  # exactly there, not at a deadline
        assert not tasks[2].done()  # due after the moment asked: still asleep
        tasks[2].cancel()
        return woken

    assert run_virtual(main) == [("a", 10.0), ("b", 20.0)]


def test_time_stands_still_outside_run_until() -> None:
    """Setting a run up and stopping it take real time, never virtual time."""

    async def main(run: VirtualRun) -> bool:
        sleeping = asyncio.create_task(run.time.sleep(1))
        await asyncio.sleep(0.05)  # real time: the loop is idle, nobody asked time to pass
        still_asleep = not sleeping.done()
        sleeping.cancel()
        return still_asleep

    assert run_virtual(main)


def test_time_does_not_move_while_something_is_in_flight() -> None:
    """Idle is not enough: an answer may be on its way. Time waits for it in real time."""

    async def main(run: VirtualRun) -> list[str]:
        time, seen = run.time, []
        in_flight = True
        run.watch(lambda: not in_flight, lambda: "the answer is on its way")

        async def answer_arrives() -> None:
            nonlocal in_flight
            await asyncio.sleep(0.05)  # real time, as a frame on a socket would take
            seen.append("answer")
            in_flight = False

        async def timer() -> None:
            await time.sleep(30)
            seen.append("timer")

        tasks = [asyncio.create_task(answer_arrives()), asyncio.create_task(timer())]
        await run.run_for(60)
        await asyncio.gather(*tasks)
        return seen

    # Without the rule, the timer (virtual, instant) would fire before the answer.
    assert run_virtual(main) == ["answer", "timer"]


def test_a_run_that_never_comes_to_rest_fails_and_says_who_is_not() -> None:
    async def main(run: VirtualRun) -> None:
        run.watch(lambda: False, lambda: "CP_1: its CALL waits for an answer")
        sleeping = asyncio.create_task(run.time.sleep(1))
        try:
            await run.run_for(60)
        finally:
            sleeping.cancel()

    with pytest.raises(StuckError, match="CP_1: its CALL waits for an answer"):
        run_virtual(main, stuck_after_s=0.2)


def test_waiting_for_something_outside_the_simulation_has_no_limit() -> None:
    """A model's reply takes as long as it takes: that is not a run that stopped moving."""

    async def main(run: VirtualRun) -> bool:
        waiting = True
        run.watch(lambda: not waiting, lambda: "a model request is out", lambda: waiting)

        async def reply() -> None:
            nonlocal waiting
            await asyncio.sleep(0.6)  # three times the limit below
            waiting = False

        task = asyncio.create_task(reply())
        await run.run_for(60)
        return task.done()

    assert run_virtual(main, stuck_after_s=0.2)


# --- Who is at rest -----------------------------------------------------------------------


def _csms(pending: dict[str, str], in_flight: int = 0) -> CentralSystem:
    """Just what the rules read from a CSMS."""
    registry = SimpleNamespace(get=lambda charger_id: None)
    stand_in = SimpleNamespace(
        pending_commands=pending, commands_in_flight=in_flight, registry=registry
    )
    return cast(CentralSystem, stand_in)


def test_a_command_is_at_rest_only_if_a_fault_dropped_it() -> None:
    """Sent and not answered: the answer is on its way, unless the charger never got the
    command. Then only the answer timeout, a sleep on the clock, ends the wait."""
    assert command_at_rest(_csms({}), "CP_1", dropped=set())
    assert not command_at_rest(_csms({"CP_1": "id-1"}), "CP_1", dropped=set())
    assert command_at_rest(_csms({"CP_1": "id-1"}), "CP_1", dropped={"id-1"})
    assert command_at_rest(_csms({"CP_2": "id-2"}), "CP_1", dropped=set())  # another charger's


@pytest.mark.parametrize(
    ("state", "asleep", "in_flight", "at_rest"),
    [
        (State.IDLE, 0, 0, True),
        (State.MODEL, 0, 0, False),  # the reply comes in real time
        (State.TOOL, 1, 0, True),  # a wait, an approval's timeout: only time ends it
        (State.TOOL, 0, 1, True),  # one of its commands: command_at_rest() says which kind
        (State.TOOL, 0, 0, False),  # a tool at work, e.g. in a thread
    ],
)
def test_when_an_agent_is_at_rest(state: State, asleep: int, in_flight: int, at_rest: bool) -> None:
    agent = cast(Agent, SimpleNamespace(state=state))
    operations = cast(Operations, SimpleNamespace(asleep=asleep, commanding=in_flight))
    assert agent_at_rest(agent, operations) is at_rest


@pytest.mark.parametrize(
    ("working", "asleep", "commanding", "at_rest"),
    [
        (0, 0, 0, True),  # nothing in hand
        (2, 1, 1, True),  # one waits on the clock, the other for its command
        (2, 1, 0, False),  # one of the two is still at work
        (1, 0, 0, False),
    ],
)
def test_when_the_script_is_at_rest(
    working: int, asleep: int, commanding: int, at_rest: bool
) -> None:
    """Each incident in hand is in a tool that waits. The commands counted are its own:
    the agent's, on the same CSMS, say nothing about the script."""
    script = cast(Level1, SimpleNamespace(working=working))
    operations = cast(Operations, SimpleNamespace(asleep=asleep, commanding=commanding))
    assert script_at_rest(script, operations) is at_rest


def test_whoever_is_not_at_rest_is_named() -> None:
    """What StuckError shows: one line per party that keeps time from moving."""
    booting = SimpleNamespace(
        id="CP_1", link_state=LinkState.CONNECTING, connected=True, pending_call="id-9"
    )
    asleep = SimpleNamespace(
        id="CP_2", link_state=LinkState.WAITING, connected=False, pending_call=None
    )
    engine = SimpleNamespace(dropped=defaultdict(set), holding=defaultdict(int))
    agent = (
        SimpleNamespace(state=State.MODEL),
        SimpleNamespace(asleep=0, commanding=0, actor="agent:x"),
    )
    rest = Rest(
        ManualTime(),
        cast(list[VirtualCharger], [booting, asleep]),
        _csms({"CP_1": "id-3"}, in_flight=1),
        cast(FaultEngine, engine),
        cast(list[tuple[Agent, Operations]], [agent]),
    )

    assert not rest.at_rest() and rest.waiting_for_a_model()
    explained = rest.explain()
    assert "CP_1: link connecting" in explained
    assert "connected=True, the CSMS says otherwise" in explained
    assert "its CALL id-9 waits for an answer" in explained
    assert "the CSMS's command id-3 waits for its answer" in explained
    assert "agent:x: model" in explained
    assert "CP_2" not in explained  # asleep until it reconnects: at rest


# --- A whole world ------------------------------------------------------------------------

DRIVERS = Drivers(
    mean_idle_minutes=1,
    charge_minutes=MinMax(min=1, max=2),
    driver_stop_share=0.5,
    stay_after_stop_minutes=MinMax(min=0.1, max=0.3),
    refused_tag_share=0.1,
    tag_first_share=0.3,
)


def _fleet(seed: int) -> Fleet:
    """A-001..A-007 with 2 connectors, B-001 with 1, drivers on every free connector.
    The heartbeat interval and the tags are the test CSMS's."""
    return Fleet(
        seed=seed,
        heartbeat_interval=HEARTBEAT_INTERVAL,
        startup_jitter_seconds=10.0,
        templates=[
            ChargerTemplate(
                id_prefix="A-", vendor="V", model="M", connectors=2, count=7, current="AC"
            ),
            ChargerTemplate(
                id_prefix="B-", vendor="W", model="N", connectors=1, count=1, current="DC"
            ),
        ],
        usage=DRIVERS,
    )


TAG = {"id_tag": ACCEPTED_TAG}
# What makes a run hard to reproduce: lost answers and their timeouts (C1, C2), frames
# held (A4), a network outage (N5), reboots (A2's power cut), a connector that keeps
# changing (B7), and drivers all around.
EVERYTHING = [
    FaultEntry(fault="A2", charger="A-001", at=20),
    FaultEntry(fault="C1", charger="A-002", connector=2, at=5, params=TAG),
    FaultEntry(fault="C2", charger="A-003", connector=1, at=5, params=TAG),
    FaultEntry(fault="C5", charger="A-003", connector=2, at=5, params=TAG),
    FaultEntry(fault="N5", charger="A-004", connector=1, at=5, params=TAG),
    FaultEntry(fault="B7", charger="A-005", connector=1, at=30),
    FaultEntry(fault="B5", charger="A-005", connector=2, at=30),
    FaultEntry(fault="A4", charger="A-006", at=20),
    FaultEntry(fault="B4", charger="A-007", connector=1, at=10, params=TAG),
    FaultEntry(fault="B1", charger="B-001", connector=1, at=25),
]


def _logs(folder: Path) -> tuple[bytes, bytes]:
    return (folder / MESSAGE_LOG).read_bytes(), (folder / INCIDENT_LOG).read_bytes()


def _run_without_a_model(folder: Path, seed: int, seconds: float = 900) -> tuple[bytes, bytes]:
    async def main(run: VirtualRun) -> None:
        world = virtual_world(
            run, _fleet(seed), EVERYTHING, TEST_AUTHORIZATION, folder, Thresholds.demo()
        )
        async with world:
            await run.run_for(seconds)

    run_virtual(main)
    return _logs(folder)


def test_the_same_seed_gives_byte_identical_logs(tmp_path: Path) -> None:
    """A fleet with drivers, ten problems and the detector, for 15 minutes of virtual
    time: the CSMS log and the incident log are the same bytes, run after run."""
    runs = [_run_without_a_model(tmp_path / str(n), seed=7) for n in range(RUNS)]

    messages, incidents = runs[0]
    assert messages.count(b"\n") > 500 and incidents.count(b"\n") >= 8  # a real run
    for n, other in enumerate(runs[1:], start=1):
        assert other[1] == incidents, f"run {n}: another incident log"
        assert other[0] == messages, f"run {n}: another CSMS log"


_VALIDATE = ocpp.charge_point.validate_payload  # the real one, before any test patches it


def _slow_machine(monkeypatch: pytest.MonkeyPatch, delays: random.Random) -> None:
    """One payload validation in five takes up to 5 ms of *real* time more, on either side
    and for requests and answers alike: frames then arrive later, and in another order
    between chargers, than on a quiet machine. (ocpp validates every payload it sends or
    receives, in a thread: ocpp 2.1.0, charge_point.py.)"""

    async def validate(message: Any, ocpp_version: str) -> None:
        if delays.random() < 0.2:
            await asyncio.sleep(delays.uniform(0, 0.005))
        await _VALIDATE(message, ocpp_version)

    monkeypatch.setattr(ocpp.charge_point, "validate_payload", validate)


def test_a_run_does_not_depend_on_how_fast_the_machine_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Time only moves once nothing is in flight, however long that takes: a run on a
    machine that is slow at random moments is the same run, byte for byte."""
    quiet = _run_without_a_model(tmp_path / "quiet", seed=7, seconds=300)
    for n in range(RUNS):
        _slow_machine(monkeypatch, random.Random(n))
        slow = _run_without_a_model(tmp_path / f"slow-{n}", seed=7, seconds=300)
        assert slow[1] == quiet[1], f"slow run {n}: another incident log"
        assert slow[0] == quiet[0], f"slow run {n}: another CSMS log"


def test_another_seed_gives_another_run(tmp_path: Path) -> None:
    """Identical logs must come from the seed, not from a run where nothing happens."""
    assert _run_without_a_model(tmp_path / "7", 7, 300) != _run_without_a_model(
        tmp_path / "8", 8, 300
    )


# --- With a model that takes its (real) time ----------------------------------------------

INC = "$INCIDENT"


def _on(charger_id: str) -> dict[str, Any]:
    return {"incident_id": INC, "charger_id": charger_id}


def _close(outcome: str, **more: Any) -> Step:
    return [("close_incident", {"incident_id": INC, "outcome": outcome, "summary": "x", **more})]


def _runbook(runbook: str) -> tuple[str, dict[str, Any]]:
    return ("choose_runbook", {"incident_id": INC, "runbook": runbook, "reason": "x"})


def _verified(charger_id: str) -> Step:
    return [
        ("get_charger", _on(charger_id)),
        ("record_verification", {"incident_id": INC, "checked": "x", "passed": True}),
    ]


def _wait(seconds: float) -> Step:
    return [("wait", {"incident_id": INC, "seconds": seconds, "reason": "x"})]


_HEARTBEAT = {"key": "HeartbeatInterval", "value": str(HEARTBEAT_INTERVAL), "reason": "sheet"}
# One problem per charger, and what the "model" does about each: a configuration fix with
# its wait, a Reset with approval and a reboot, two Resets that get no answer and an
# escalation, and planned maintenance looked at twice (a follow-up reopens it).
WORKED = [
    FaultEntry(fault="A1", charger="A-001", at=20, params={"value": "0"}),
    FaultEntry(fault="B1", charger="B-001", connector=1, at=25),
    FaultEntry(fault="A4", charger="A-006", at=20, params={"recovers": "no"}),
    FaultEntry(fault="N2", charger="A-005", connector=1, at=30),
]
SCRIPTS: Mapping[str, Sequence[Step]] = {
    "A-001": [
        [("get_configuration", {**_on("A-001"), "keys": ["HeartbeatInterval"]})],
        [
            _runbook("RB-01"),
            ("change_configuration", {**_on("A-001"), **_HEARTBEAT, "dry_run": True}),
            ("change_configuration", {**_on("A-001"), **_HEARTBEAT, "dry_run": False}),
        ],
        _wait(2 * HEARTBEAT_INTERVAL + 1),
        _verified("A-001"),
        _close("resolved"),
    ],
    "B-001": [
        [("get_charger", _on("B-001")), ("get_transactions", _on("B-001"))],
        [_runbook("RB-02"), ("reset_charger", {**_on("B-001"), "kind": "soft", "reason": "x"})],
        _wait(60),
        _verified("B-001"),
        _close("resolved"),
    ],
    "A-006": [
        [("get_configuration", {**_on("A-006"), "keys": ["HeartbeatInterval"]})],
        [_runbook("RB-01"), ("reset_charger", {**_on("A-006"), "kind": "soft", "reason": "x"})],
        [("reset_charger", {**_on("A-006"), "kind": "hard", "reason": "x"})],
        [
            (
                "escalate",
                {**_on("A-006"), "family": "charger unresponsive", "diagnosis": "both resets"},
            )
        ],
        _close("escalated"),
    ],
    "A-005": [
        [("get_maintenance_schedule", _on("A-005")), ("get_charger", _on("A-005"))],
        _close("no action needed", check_again_in_minutes=3),
        [("get_maintenance_schedule", _on("A-005"))],  # the follow-up, 3 minutes later
        _close("no action needed"),
    ],
}


class ScriptsByCharger:
    """A "model" with one script per charger (the incidents of a run are worked in the
    order the detector raises them, which the scripts need not know). An incident on any
    other charger is looked at and closed. With `delay`, each reply first takes that many
    seconds of *real* time (asked anew for each reply), as a model's does."""

    name = "scripted"

    def __init__(self, delay: Callable[[], float] | None, behind_the_script: bool = False) -> None:
        """`behind_the_script`: it only gets what the level-1 script handed over, after
        whatever the script did. No script of its own then: each incident is looked at
        and escalated, which can always be done."""
        self._delay = delay
        own = {} if behind_the_script else SCRIPTS
        self._scripts = {charger: ScriptedModel(*steps) for charger, steps in own.items()}
        self._behind = behind_the_script

    async def turn(
        self, system: str, tools: Sequence[ToolSpec], messages: Sequence[Mapping[str, Any]]
    ) -> ModelTurn:
        if self._delay is not None:
            await asyncio.sleep(self._delay())  # real time
        found = re.search(r"^Charger: (\S+)$", str(messages[0]["content"]), re.MULTILINE)
        assert found, "no charger in the hand-over"
        charger_id = found.group(1)
        if charger_id not in self._scripts:
            look: Step = [("get_charger", _on(charger_id))]
            tell: Step = [
                ("escalate", {**_on(charger_id), "family": "other", "diagnosis": "handed to us"})
            ]
            then = [tell, _close("escalated")] if self._behind else [_close("no action needed")]
            self._scripts[charger_id] = ScriptedModel(look, *then, repeat_last=True)
        return await self._scripts[charger_id].turn(system, tools, messages)

    def cost_usd(self, usage: Usage) -> float:
        return 0.0


def _run_with_a_model(
    folder: Path,
    delay: Callable[[], float] | None,
    faults: Sequence[FaultEntry] = WORKED,
    seconds: float = 900,
    stuck_after_s: float = 30.0,
    script: bool = False,
) -> tuple[bytes, bytes]:
    async def main(run: VirtualRun) -> None:
        world = virtual_world(
            run,
            _fleet(7),
            faults,
            TEST_AUTHORIZATION,
            folder,
            Thresholds.demo(),
            model=ScriptsByCharger(delay, behind_the_script=script),
            script=script,
            runbooks=RUNBOOKS,
        )
        async with world:
            await run.run_for(seconds)

    run_virtual(main, stuck_after_s)
    return _logs(folder)


def _closures(folder: Path) -> list[tuple[str, str, dict[str, Any]]]:
    """(charger, outcome, usage) of every closure in the incident log, in order."""
    return [
        (event.charger_id, event.details["outcome"], event.details["usage"])
        for event in read_incident_log(folder / INCIDENT_LOG)
        if event.event == Event.CLOSED
    ]


def _requests(folder: Path) -> list[dict[str, Any]]:
    lines = (folder / TRANSCRIPT).read_text().splitlines()
    return [line for line in map(json.loads, lines) if line["kind"] == "request"]


def _up_to_30_ms(seed: int) -> Callable[[], float]:
    delays = random.Random(seed)
    return lambda: delays.uniform(0, 0.03)


def test_a_run_does_not_depend_on_how_long_the_model_takes(tmp_path: Path) -> None:
    """Virtual time is frozen while a model request is out, and every tool returns only
    once the run is at rest: replies that take 0 to 30 ms of real time, drawn differently
    each run, give the same CSMS log and the same incident log as instant replies."""
    instant = _run_with_a_model(tmp_path / "instant", delay=None)
    delayed = [_run_with_a_model(tmp_path / f"delayed-{n}", _up_to_30_ms(n)) for n in range(RUNS)]

    # The run did what the scripts say: otherwise identical logs would prove little.
    incidents = fold(read_incident_log(tmp_path / "instant" / INCIDENT_LOG))
    closed = {(i.charger_id, i.outcome.value if i.outcome else i.status.value) for i in incidents}
    assert {
        ("A-001", "resolved"),
        ("B-001", "resolved"),
        ("A-006", "escalated"),
        ("A-005", "no action needed"),
    } <= closed
    for n, other in enumerate(delayed):
        assert other[1] == instant[1], f"delayed run {n}: another incident log"
        assert other[0] == instant[0], f"delayed run {n}: another CSMS log"


def test_a_model_slower_than_the_watchdog_is_not_a_run_that_stopped(tmp_path: Path) -> None:
    """While a model request is out the run is not at rest, for as long as the request
    takes: a real call with retries can take minutes, and its only bound is the model
    client's own timeout. The watchdog (0.2 s here) is for the simulation, and every
    reply of this "model" takes 0.5 s."""
    planned = [FaultEntry(fault="N2", charger="A-005", connector=1, at=30)]
    folder = tmp_path / "slow-model"
    _run_with_a_model(folder, lambda: 0.5, planned, seconds=420, stuck_after_s=0.2)

    requests = _requests(folder)
    # Each request took more than twice the watchdog (a sleep may end a hair early).
    assert len(requests) == 4 and all(request["latency_s"] > 0.45 for request in requests)
    # When each left, by the real clock: one after the other, each after the last reply.
    sent = [datetime.fromisoformat(request["sent_at_wall"]) for request in requests]
    assert all(later - earlier > timedelta(seconds=0.45) for earlier, later in pairwise(sent))
    assert [(charger, outcome) for charger, outcome, _ in _closures(folder)] == [
        ("A-005", "no action needed"),  # looked at during its window
        ("A-005", "no action needed"),  # and again at the follow-up
    ]


def test_a_model_turn_costs_three_seconds_of_virtual_time(tmp_path: Path) -> None:
    """Whatever the request really took (nothing here, 30 ms in the second run): an
    incident's time is its waits on the clock plus 3 s per turn."""
    instant, slower = tmp_path / "instant", tmp_path / "slower"
    _run_with_a_model(instant, delay=None)
    _run_with_a_model(slower, delay=lambda: 0.03)

    seconds = {
        (charger, outcome, usage["turns"]): usage["seconds"]
        for charger, outcome, usage in _closures(instant)
    }
    assert seconds == {
        ("A-005", "no action needed", 2): 6.0,  # twice: at first, then at the follow-up
        ("B-001", "resolved", 5): 60 + 5 * 3,  # the wait after the Reset
        ("A-001", "resolved", 5): (2 * HEARTBEAT_INTERVAL + 1) + 5 * 3,
        # A read and two Resets that got no answer: three command timeouts of 30 s.
        ("A-006", "escalated", 5): 3 * 30 + 5 * 3,
    }
    assert [usage["seconds"] for *_, usage in _closures(slower)] == [
        usage["seconds"] for *_, usage in _closures(instant)
    ]
    # The real time of each request is on record, apart: the only value that differs.
    assert all(request["latency_s"] >= 0 for request in _requests(instant))
    assert all(request["latency_s"] > 0.02 for request in _requests(slower))


# --- The same proofs with the level-1 script, alone and with the agent behind it -----------


def _run_with_the_script(folder: Path, seed: int, seconds: float = 900) -> tuple[bytes, bytes]:
    async def main(run: VirtualRun) -> None:
        world = virtual_world(
            run,
            _fleet(seed),
            EVERYTHING,
            TEST_AUTHORIZATION,
            folder,
            Thresholds.demo(),
            script=True,
            runbooks=RUNBOOKS,
        )
        async with world:
            await run.run_for(seconds)

    run_virtual(main)
    return _logs(folder)


def test_the_script_alone_gives_byte_identical_logs_for_a_seed(tmp_path: Path) -> None:
    """Ten problems at once, each incident worked in a task of its own: the same seed
    gives the same CSMS log and the same incident log. It is what lets a run of the script
    stand for any other run of it (a hybrid run where nothing is handed over is this run)."""
    runs = [_run_with_the_script(tmp_path / str(n), seed=7) for n in range(RUNS)]

    events = read_incident_log(tmp_path / "0" / INCIDENT_LOG)
    acted = [e for e in events if e.event == Event.ACTION_APPLIED and e.actor == "script"]
    handed = [e for e in events if e.event == Event.ESCALATED and e.details["cause"] != "decision"]
    assert len(acted) >= 5 and len(handed) >= 1  # it worked, and it gave some up
    for n, other in enumerate(runs[1:], start=1):
        assert other[1] == runs[0][1], f"run {n}: another incident log"
        assert other[0] == runs[0][0], f"run {n}: another CSMS log"


def test_the_script_with_the_agent_behind_it_does_not_depend_on_the_model_s_time(
    tmp_path: Path,
) -> None:
    """The third arm: what the script hands over goes to a "model" whose replies take 0 to
    30 ms of real time. The same logs as with instant replies."""
    instant = _run_with_a_model(tmp_path / "instant", None, EVERYTHING, script=True)
    delayed = [
        _run_with_a_model(tmp_path / f"delayed-{n}", _up_to_30_ms(n), EVERYTHING, script=True)
        for n in range(RUNS)
    ]

    events = read_incident_log(tmp_path / "instant" / INCIDENT_LOG)
    actors = {e.actor for e in events}
    assert {"detector", "script", "agent:scripted"} <= actors  # both levels worked
    for n, other in enumerate(delayed):
        assert other[1] == instant[1], f"delayed run {n}: another incident log"
        assert other[0] == instant[0], f"delayed run {n}: another CSMS log"
