"""Faults in a whole fleet run: reproducible from the seed, isolated per charger, and never
visible as ground truth on what the agent will see. Plus the `--scenario` CLI.
"""

import asyncio
import io
import json
import signal
import sys
from collections import defaultdict
from collections.abc import Collection
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from typing import Any, cast

import pytest
from ocpp.v16.enums import ChargePointStatus as S

import fakes
from fakes import (
    ACCEPTED_TAG,
    DEFAULT_ID_TAGS,
    HEARTBEAT_INTERVAL,
    TEST_AUTHORIZATION,
    running_csms,
    wait_until,
)
from ground_truth_guard import ENGINE_WORDS, FAULT_IDS
from ocpp_ops.charger.charger import VirtualCharger
from ocpp_ops.csms.escalation import EscalationFamily
from ocpp_ops.eval.rest import call_at_rest, csms_agrees, link_at_rest
from ocpp_ops.faults.catalog import FAULTS, MAINTENANCE_NOTE, WrongHeartbeatInterval
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.faults.evaluate import Result, evaluate
from ocpp_ops.faults.ground_truth import ground_truth, write_ground_truth
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.fleet.__main__ import _for_at_most, main
from ocpp_ops.fleet.config import ChargerTemplate, Fleet, MinMax, Usage
from ocpp_ops.fleet.launcher import FleetMember, build_fleet, run_fleet
from ocpp_ops.fleet.reference import sheets_by_charger, standard_config
from ocpp_ops.fleet.usage import TagPool
from ocpp_ops.virtual_time import ManualTime
from sim import (
    asleep,
    assert_closed_cleanly,
    blocked_by_lost_call,
    connection_timers,
    lost_call_timers,
    read_log,
)

JITTER = 10.0
RUN_SECONDS = 300
SCENARIO_NAME = "all-part-1"


# Demo-speed drivers, for the faults that need sessions (part 2b).
DRIVERS = Usage(
    mean_idle_minutes=1,
    charge_minutes=MinMax(min=1, max=2),
    driver_stop_share=0.5,
    stay_after_stop_minutes=MinMax(min=0.1, max=0.3),
    refused_tag_share=0,
    tag_first_share=0.3,
)
# Real time: what a lost answer costs a run (the charger default is 30 s).
CALL_TIMEOUT_S = 0.5


def _fleet(seed: int = 7, drivers: bool = False) -> Fleet:
    """A-001..A-003 with 2 connectors, B-001 with 1; with drivers, A-001..A-005. Heartbeat
    interval as the test CSMS's, so the standard sheet matches what it imposes."""
    return Fleet(
        seed=seed,
        heartbeat_interval=HEARTBEAT_INTERVAL,
        startup_jitter_seconds=JITTER,
        templates=[
            ChargerTemplate(id_prefix="A-", vendor="V", model="M", connectors=2,
                            count=5 if drivers else 3, current="AC"),
            ChargerTemplate(id_prefix="B-", vendor="W", model="N", connectors=1, count=1,
                            current="DC"),
        ],
        usage=DRIVERS if drivers else None,
    )  # fmt: skip


ALL_FAULTS = [
    FaultEntry(fault="A1", charger="A-001", at=20),  # value drawn from the seed
    FaultEntry(fault="B1", charger="A-002", connector=2, at=25),
    FaultEntry(fault="B5", charger="A-002", connector=1, at=30),
    FaultEntry(fault="C3", charger="B-001", at=35),
    FaultEntry(fault="N1", charger="A-003"),
]
TAG = {"id_tag": ACCEPTED_TAG}
PART_2A_FAULTS = [
    FaultEntry(fault="A2", charger="A-001", at=20),
    FaultEntry(fault="B2", charger="A-002", connector=1, at=25),
    FaultEntry(fault="B7", charger="A-002", connector=2, at=30),
    FaultEntry(fault="B3", charger="A-003", connector=1, at=35),
    FaultEntry(fault="N3", charger="A-003", connector=2, at=15, params=TAG),
    FaultEntry(fault="C4", charger="B-001", at=20),
    FaultEntry(fault="N4", charger="B-001", connector=1, at=10, params=TAG),
]
# The faults with sessions (their own; drivers on the other connectors). One fault per
# target. B4 after C1 on the same charger: at the same instant, B4's own driver would wait
# behind C1's lost StartTransaction, an injection in progress for a whole answer timeout
# (the harness only moves time when no injection is in progress).
PART_2B_FAULTS = [
    FaultEntry(fault="A4", charger="A-001", at=20),  # quiet: no drivers on A-001
    FaultEntry(fault="B4", charger="A-002", connector=1, at=10, params=TAG),
    FaultEntry(fault="C1", charger="A-002", connector=2, at=5, params=TAG),
    FaultEntry(fault="C2", charger="A-003", connector=1, at=5, params=TAG),
    FaultEntry(fault="C5", charger="A-003", connector=2, at=5, params=TAG),
    FaultEntry(fault="N5", charger="A-004", connector=1, at=5, params=TAG),
    FaultEntry(fault="B5", charger="A-005", connector=1, at=30),
    FaultEntry(fault="N2", charger="B-001", connector=1, at=30),
]
# Nobody acts in these runs: every fault is still there, and the no-fault ones were rightly
# left alone. B5's maintenance window (20 to 60 minutes) has not ended when these runs do:
# until then it is planned work, with nothing to diagnose.
UNTOUCHED = {
    **dict.fromkeys([f for f in FAULTS if not f.startswith("N")], Result.NOT_RESOLVED),
    **dict.fromkeys([f for f in FAULTS if f.startswith("N")], Result.NO_ACTION_CORRECT),
    "B5": Result.NO_SYMPTOM,
}
FAULT_SETS = pytest.mark.parametrize(
    "faults", [ALL_FAULTS, PART_2A_FAULTS, PART_2B_FAULTS], ids=["part1", "2a", "2b"]
)


def _timers(member: FleetMember, engine: FaultEngine) -> int:
    """Timers of one settled charger: offline, its start-up (or reconnect) delay; online,
    its heartbeat. Then meter sampling, ConnectionTimeOut and one sleep per driver (drivers
    start with the charger, after its start-up delay: once it has booted). A task whose
    frame a fault holds (A4) is blocked, not asleep."""
    charger = member.charger
    if not charger.booted:
        offline_or_heartbeat = 1
    else:
        offline_or_heartbeat = 1 if charger.config.heartbeat_interval > 0 else 0
    sampling = charger.active_transactions if charger.config.meter_value_sample_interval else 0
    drivers = len(member.drivers) if charger.boot_time is not None else 0
    dropped = engine.dropped[charger.id]
    busy = sum(d.busy for d in member.drivers) if drivers else 0
    lost = lost_call_timers(charger, dropped) - blocked_by_lost_call(charger, dropped, busy)
    asleep = offline_or_heartbeat + sampling + connection_timers(charger) + drivers + lost
    return asleep - engine.holding[charger.id]


def _faults_need_drivers(entries: list[FaultEntry]) -> bool:
    return any(e.fault in ("B4", "C1", "C2", "C5", "N5") for e in entries)


async def _run(
    entries: list[FaultEntry],
    run_dir: Path,
    seed: int = 7,
    drivers: bool | None = None,
    settle_within: float = fakes.WAIT_TIMEOUT_SECONDS,
    run_within: float | None = None,
    only: Collection[str] | None = None,
    seconds: float = RUN_SECONDS,
) -> dict[str, Any]:
    """Run the fleet with these faults for `seconds` of virtual time. Returns each
    charger's CSMS log lines, the ground truth with its evaluation, the CSMS registry's
    view of each charger, and what the agent could see (registry dumps, log text, standard
    sheet).

    `only`: a subset of the fleet's chargers (each keeps its own seeded run).
    `settle_within`: wall-time budget of one settle step; `run_within`: of the whole run
    (None: no limit). Each fails with the state of every charger, so that a slow run ends
    on a diagnosis, before the test's own timeout ends it on a bare stack."""
    time = ManualTime()
    if drivers is None:
        drivers = _faults_need_drivers(entries)
    fleet = _fleet(seed, drivers=drivers)
    async with running_csms(time, run_dir / "csms.jsonl") as csms:
        engine = FaultEngine(
            entries,
            seed,
            now=time,
            sleep=time.sleep,
            maintenance=csms.central_system.maintenance,
            registrations=csms.central_system.registrations,
        )
        members = build_fleet(
            fleet,
            csms.url,
            now=time,
            sleep=time.sleep,
            tags=TagPool.from_authorization(TEST_AUTHORIZATION),
            hooks=engine,
            only=only,
            quiet=engine.quiet_chargers,
            reserved=engine.reserved_connectors,
            call_timeout=CALL_TIMEOUT_S,
        )
        chargers = {m.charger.id: m.charger for m in members}

        checks = 0  # settled() evaluations: what a dense poll costs

        def settled() -> bool:
            nonlocal checks
            checks += 1
            # Offline, transaction messages wait in the queue: only online ones must drain.
            # Offline, or behind a lost call, transaction messages wait: no answer comes.
            delivered = all(
                c.queued_messages == 0 or not c.booted or lost_call_timers(c, engine.dropped[c.id])
                for c in chargers.values()
            )
            # Explicit states, not a count that a transient can match by chance: no
            # session being torn down, no answer on its way.
            at_rest = all(
                link_at_rest(c)
                and csms_agrees(c, csms.registry)
                and call_at_rest(c, engine.dropped[c.id], engine.holding[c.id])
                for c in chargers.values()
            )
            expected = sum(_timers(m, engine) for m in members) + engine.timers
            # call_at_rest() above is the in-flight rule here: the answer timer of a call a
            # fault dropped is among the expected sleeps.
            counted = asleep(time, expected, answer_timer_expected=True)
            return delivered and at_rest and engine.injecting == 0 and counted

        def diagnosis() -> str:
            """Every sub-condition of settled(), per charger: why it is false."""
            expected = sum(_timers(m, engine) for m in members) + engine.timers
            lines = [
                f"virtual {time().time()}: sleepers {time.sleeper_count}, expected {expected} "
                f"(engine timers {engine.timers}, injecting {engine.injecting})"
            ]
            for member in members:
                c, dropped = member.charger, engine.dropped[member.charger.id]
                lost = c.pending_call in dropped if c.pending_call else None
                lines.append(
                    f"  {c.id}: link={c.link_state.value} booted={c.booted} "
                    f"queued={c.queued_messages} pending={c.pending_call} lost={lost} "
                    f"csms_agrees={csms_agrees(c, csms.registry)} "
                    f"heartbeat_in_call={c.heartbeat_in_call} "
                    f"busy={[d.busy for d in member.drivers]} holding={engine.holding[c.id]} "
                    f"timers={_timers(member, engine)} "
                    f"statuses={[c.connector(i).status.value for i in c.connector_ids[1:]]}"
                )
            return "\n".join(lines)

        def run_state() -> str:
            elapsed = perf_counter() - started
            return (
                f"{elapsed:.1f} s of wall time, {checks} settled() evaluations, virtual "
                f"time {time().time()}, next deadline "
                f"{time.next_deadline.time() if time.next_deadline else None}"
            )

        async def settle() -> None:
            # One step may take settle_within, but never more than what the run has left.
            left = None if run_within is None else run_within - (perf_counter() - started)
            within = settle_within if left is None else max(0.0, min(settle_within, left))
            try:
                await wait_until(settled, within)
            except TimeoutError:
                first = diagnosis()
                await asyncio.sleep(0.5)  # real time, no polling: does it settle then?
                why = (
                    f"the run used up its {run_within} s budget"
                    if within < settle_within
                    else f"one step did not settle within {settle_within} s"
                )
                raise AssertionError(
                    f"{why} ({run_state()}):\n{first}\n"
                    f"after 0.5 s more without polling, settled={settled()}:\n{diagnosis()}"
                ) from None

        started = perf_counter()
        fleet_task = asyncio.create_task(run_fleet(members, time.sleep))
        engine_task = asyncio.create_task(engine.run(chargers))
        try:
            await settle()
            until = time() + timedelta(seconds=seconds)
            while (deadline := time.next_deadline) is not None and deadline <= until:
                time.advance_to_next()
                await settle()
            time.current = until

            records = read_log(csms.log_path)
            outcomes = evaluate(
                engine, chargers, csms.registry, sheets_by_charger(fleet), records, time()
            )
            registry = {state.id: state for state in csms.registry.all()}
            registry_dumps = [state.model_dump_json() for state in registry.values()]
            windows = csms.central_system.maintenance.windows()
        except BaseException as error:
            # Stop the fleet whatever happened; if that fails too, it is a note on the
            # original error, which stays the one reported.
            try:
                await _stop(engine_task, fleet_task)
            except AssertionError as stop_failure:
                error.add_note(f"Stopping the fleet failed too:\n{stop_failure}")
            raise
        # A charger that is offline at the end (N5's outage, a reconnect delay) has no
        # connection to close: the clean stop is checked on those that are connected.
        connected = [charger_id for charger_id, c in chargers.items() if c.connected]
        await _stop(engine_task, fleet_task)
        for charger_id in connected:
            await assert_closed_cleanly(csms, charger_id)

    per_charger: dict[str, list[Any]] = defaultdict(list)
    for r in records:
        per_charger[r.charger_id].append(
            (r.timestamp, r.direction, r.message_type, r.message_id, r.action, r.payload)
        )
    return {
        "seconds": perf_counter() - started,  # wall time, from the fleet's start
        "settle_checks": checks,
        "lines": dict(per_charger),
        "truth": ground_truth(SCENARIO_NAME, seed, engine.placed, outcomes),
        "registry": registry,
        "windows": windows,
        "visible": [
            *registry_dumps,
            (run_dir / "csms.jsonl").read_text(),
            json.dumps(standard_config(fleet)),
            json.dumps([w.model_dump(mode="json") for w in windows]),
        ],
    }


STOP_SECONDS = 5.0  # a stop takes milliseconds; as fakes.running_csms


async def _stop(*tasks: asyncio.Task[None]) -> None:
    """Cancel the tasks and wait for them, at most STOP_SECONDS. A task still running then
    swallowed its cancellation (a bug): fail with the stack of every task left."""
    for task in tasks:
        task.cancel()
    _, pending = await asyncio.wait(tasks, timeout=STOP_SECONDS)
    if pending:
        stacks = io.StringIO()
        for task in asyncio.all_tasks():
            if task is not asyncio.current_task():
                task.print_stack(file=stacks)
        raise AssertionError(
            f"{len(pending)} task(s) still running {STOP_SECONDS} s after their "
            f"cancellation:\n{stacks.getvalue()}"
        )
    for task in tasks:
        if not task.cancelled() and task.exception() is not None:
            raise task.exception()  # type: ignore[misc]


# --- Faults that play their own session ------------------------------------------------------

OWN_AT = 5
# Seconds after `at` by which each of them shows: the longest drawn delay (60 s: the end of
# B4's and C2's session), then a lost attempt and its reconnect (0.5 s + 1 s at most here).
SHOWN_WITHIN = 65
# One per charger, each on connector 1; the fleet's drivers use every other connector.
OWN_SESSION_FAULTS = [
    FaultEntry(fault="B4", charger="A-001", connector=1, at=OWN_AT, params=TAG),
    FaultEntry(fault="C1", charger="A-002", connector=1, at=OWN_AT, params=TAG),
    FaultEntry(fault="C2", charger="A-003", connector=1, at=OWN_AT, params=TAG),
    FaultEntry(fault="C5", charger="A-004", connector=1, at=OWN_AT, params=TAG),
    FaultEntry(fault="N5", charger="A-005", connector=1, at=OWN_AT, params=TAG),
    FaultEntry(fault="N4", charger="B-001", connector=1, at=OWN_AT, params=TAG),
]


def _since_first_boot(fault: dict[str, Any]) -> timedelta:
    injected, booted = fault["injected_at"], fault["first_boot_at"]
    return datetime.fromisoformat(injected) - datetime.fromisoformat(booted)


@pytest.mark.parametrize("seed", range(1, 11))
async def test_own_session_faults_show_by_a_fixed_time_on_every_seed(
    tmp_path: Path, seed: int
) -> None:
    """Whatever the seed (other drivers, start-up delays, drawn delays): injected exactly
    at `at`, and the symptom is there SHOWN_WITHIN seconds later. Nothing waits for a
    random driver."""
    # Each charger boots within JITTER: all have had at + SHOWN_WITHIN since their boot.
    run = await _run(
        OWN_SESSION_FAULTS,
        tmp_path,
        seed=seed,
        drivers=True,
        seconds=JITTER + OWN_AT + SHOWN_WITHIN,
    )
    faults = {fault["fault"]: fault for fault in run["truth"]["faults"]}
    for fault in faults.values():
        assert _since_first_boot(fault) == timedelta(seconds=OWN_AT), fault["fault"]
    # The latent ones have shown: they count against whoever was watching.
    for fault_id in ("B4", "C1", "C2"):
        shown, result = faults[fault_id]["symptom_at"], faults[fault_id]["outcome"]["result"]
        assert shown is not None and result == "not resolved", fault_id

    seen = run["registry"]
    # B4: the session has ended, the connector stays Finishing.
    assert seen["A-001"].connectors[1].status == S.finishing
    assert seen["A-001"].transaction_on(1) is None
    # C1: a second start on the busy connector; the first transaction is still open.
    assert [a.kind for a in seen["A-002"].anomalies] == ["start_on_busy_connector"]
    assert int(faults["C1"]["cause"]["orphan_transaction"]) in seen["A-002"].active_transactions
    # C2: the driver has left, the CSMS still has the transaction.
    assert seen["A-003"].connectors[1].status == S.available
    assert int(faults["C2"]["cause"]["lost_transaction"]) in seen["A-003"].active_transactions
    # C5, N5, N4: their session runs.
    for charger_id in ("A-004", "A-005", "B-001"):
        assert seen[charger_id].transaction_on(1) is not None, charger_id


async def test_a_latent_fault_scores_no_symptom_yet_until_it_shows(tmp_path: Path) -> None:
    """Evaluated 10 s after `at`: B4's and C2's sessions still run (they end 20-60 s after
    their start), so there is nothing to diagnose yet. C1's lost answer has already been
    resent (0.5 s timeout here)."""
    run = await _run(OWN_SESSION_FAULTS, tmp_path, drivers=True, seconds=JITTER + OWN_AT + 10)
    results = {
        fault["fault"]: (fault["symptom_at"] is not None, fault["outcome"]["result"])
        for fault in run["truth"]["faults"]
    }
    assert results == {
        "B4": (False, "no symptom yet"),
        "C1": (True, "not resolved"),
        "C2": (False, "no symptom yet"),
        "C5": (True, "not resolved"),
        "N5": (True, "no action (correct)"),
        "N4": (True, "no action (correct)"),
    }


def test_the_connector_of_a_connector_level_fault_gets_no_driver() -> None:
    """One rule: no usage driver on the connector a fault is placed on. A driver could
    delay an injection that waits for a free connector (B1, B2, B3, B7, N3, N4) or stand
    in for the session a fault plays itself (B4, C1, C2, C5, N5)."""
    time = ManualTime()
    entries = [
        FaultEntry(fault="B1", charger="A-001", connector=2, at=5),
        FaultEntry(fault="C1", charger="A-002", connector=1, at=5, params=TAG),
        FaultEntry(fault="A1", charger="A-003", at=5),  # charger-level: drivers stay
    ]
    engine = FaultEngine(entries, 7, now=time, sleep=time.sleep)
    assert engine.reserved_connectors == {("A-001", 2), ("A-002", 1)}

    members = build_fleet(
        _fleet(drivers=True),
        "ws://unused",
        now=time,
        sleep=time.sleep,
        tags=TagPool(accepted=("TAG-OK",), refused=()),
        reserved=engine.reserved_connectors,
    )
    drivers = {m.charger.id: [d.connector_id for d in m.drivers] for m in members}
    assert drivers == {
        "A-001": [1],
        "A-002": [2],
        "A-003": [1, 2],
        "A-004": [1, 2],
        "A-005": [1, 2],
        "B-001": [1],
    }


# --- Reproducibility --------------------------------------------------------------------------


async def test_faults_waiting_on_a_charger_are_woken_in_the_order_they_started() -> None:
    """Two faults due at the same instant on one charger must always go in the same order
    (each may start a session: the order is on the wire, and in the message ids). The
    engine once kept its waiters in a set, which iterates by memory address."""
    time = ManualTime()
    engine = FaultEngine([], 0, now=time, sleep=time.sleep)
    charger = cast(VirtualCharger, SimpleNamespace(id="CP_1"))  # until() only reads its id
    ready = False
    woken: list[int] = []

    async def wait(number: int) -> None:
        await engine.until(charger, lambda: ready)
        woken.append(number)

    waiters = [asyncio.create_task(wait(number)) for number in range(50)]
    await asyncio.sleep(0)  # every waiter has started waiting
    ready = True
    engine.status_changed(charger, 1)
    await asyncio.gather(*waiters)

    assert woken == list(range(50))


@FAULT_SETS
async def test_same_seed_same_run_faults_included(tmp_path: Path, faults: list[FaultEntry]) -> None:
    first = await _run(faults, tmp_path / "a")
    second = await _run(faults, tmp_path / "b")

    fleet = _fleet(drivers=_faults_need_drivers(faults))
    assert set(first["lines"]) == {spec.id for spec in fleet.chargers()}
    assert first["lines"] == second["lines"]  # every field, timestamps and message ids
    assert first["truth"] == second["truth"]

    truth = {f["fault"]: f for f in first["truth"]["faults"]}
    assert all(f["injected_at"] is not None for f in truth.values())
    assert {f: truth[f]["outcome"]["result"] for f in truth} == {f: UNTOUCHED[f] for f in truth}
    if "A1" in truth:
        assert truth["A1"]["cause"]["HeartbeatInterval"] in WrongHeartbeatInterval.WRONG_VALUES

    path = tmp_path / "ground_truth" / "run.json"
    write_ground_truth(path, first["truth"])
    assert json.loads(path.read_text()) == json.loads(json.dumps(first["truth"]))


def _without_ids(lines: list[Any]) -> list[Any]:
    """Transaction ids come from one counter for the whole CSMS: another charger's sessions
    shift them. Everything else must be identical."""
    return [
        (*line[:5], {k: v for k, v in line[5].items() if k != "transactionId"})
        if isinstance(line[5], dict) else line
        for line in lines
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("added", "drivers"),
    [
        (FaultEntry(fault="A1", charger="B-001", at=20), False),
        # Faults that go on acting after their injection, with timers of their own.
        (FaultEntry(fault="B7", charger="B-001", connector=1, at=20), False),
        (FaultEntry(fault="N4", charger="B-001", connector=1, at=20, params=TAG), False),
        # Connection seam (a held or lost frame, an outage), with drivers everywhere.
        (FaultEntry(fault="A4", charger="B-001", at=20), True),
        (FaultEntry(fault="C1", charger="B-001", connector=1, at=5, params=TAG), True),
        (FaultEntry(fault="N5", charger="B-001", connector=1, at=5, params=TAG), True),
    ],
    ids=lambda value: value.fault if isinstance(value, FaultEntry) else None,
)
async def test_adding_a_fault_leaves_the_other_chargers_unchanged(
    tmp_path: Path, added: FaultEntry, drivers: bool
) -> None:
    one = [FaultEntry(fault="B5", charger="A-002", connector=1, at=30)]
    more = [*one, added]
    base = await _run(one, tmp_path / "one", drivers=drivers)
    extra = await _run(more, tmp_path / "more", drivers=drivers)

    assert extra["lines"]["B-001"] != base["lines"]["B-001"]
    for charger_id in set(base["lines"]) - {"B-001"}:
        assert _without_ids(extra["lines"][charger_id]) == _without_ids(base["lines"][charger_id])
    # The fault already there is injected identically.
    assert extra["truth"]["faults"][0] == base["truth"]["faults"][0]


async def test_at_counts_from_the_first_boot(tmp_path: Path) -> None:
    """Start-up jitter delays each charger's boot: a fault is due `at` seconds after its
    own charger's first accepted boot, never before it."""
    run = await _run(ALL_FAULTS, tmp_path)
    boot_call = ("in", "CALL", "BootNotification")
    boots = {
        charger_id: next(line[0] for line in lines if (line[1], line[2], line[4]) == boot_call)
        for charger_id, lines in run["lines"].items()
    }
    for fault in run["truth"]["faults"]:
        first_boot = datetime.fromisoformat(fault["first_boot_at"])
        assert first_boot == boots[fault["charger"]]
        if fault["fault"] in ("A1", "C3"):  # ready at once: injected exactly at `at`
            injected = datetime.fromisoformat(fault["injected_at"])
            assert injected - first_boot == timedelta(seconds=fault["after_first_boot_s"])
    assert len(set(boots.values())) == len(boots)  # the jitter did spread the boots


HARNESS_FLEET = ("A-002", "A-003", "A-004", "B-001")
# Bounds of the harness test, smallest first, so that a slow run ends on a diagnosis: a
# step budget (one settle step, 10 s), a run budget (each of the two runs, 60 s: ~25x the
# slowest dense run measured on 1 CPU, 2.4 s), then pytest-timeout (2 x 60 s + 2 x 0.5 s
# of diagnosis, plus setup margin).
HARNESS_STEP_S = 10.0
HARNESS_RUN_S = 60.0


@pytest.mark.timeout(150)
async def test_the_run_does_not_depend_on_when_the_harness_looks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same seed, the harness looking every 10 ms or at every loop iteration: same run. A
    state that only looks settled for an iteration or two (a session ending after a lost
    StopTransaction, C2) must never let virtual time move."""
    c2 = [FaultEntry(fault="C2", charger="A-003", connector=1, at=5, params=TAG)]
    # A small fleet, the same for both runs: A-003 and its fault, with drivers and other
    # chargers around it. settled() walks every charger at every check, and the dense
    # run checks at every loop iteration (100,000+ times on Linux): its cost is per charger.
    small = HARNESS_FLEET
    usual = await _run(c2, tmp_path / "usual", drivers=True, only=small, run_within=HARNESS_RUN_S)
    monkeypatch.setattr(fakes, "POLL_SECONDS", 0)
    # sleep(0) polling: it must observe every loop iteration, or it could miss a state that
    # lasts one or two (what this test is for). It also keeps the loop busy, so a slow
    # runner gets more time per step; that budget is not the settled() rule.
    every_iteration = await _run(
        c2,
        tmp_path / "every",
        drivers=True,
        only=small,
        settle_within=HARNESS_STEP_S,
        run_within=HARNESS_RUN_S,
    )

    for name, run in (("usual", usual), ("every iteration", every_iteration)):
        print(f"[harness] {name}: {run['seconds']:.2f} s, {run['settle_checks']} settled() checks")
    assert usual["truth"]["faults"][0]["cause"].get("lost_transaction")  # it happened
    assert every_iteration["lines"] == usual["lines"]


async def test_a_run_out_of_budget_fails_with_a_diagnosis(tmp_path: Path) -> None:
    """The whole-run budget: a run that is too slow overall (every step under its own
    budget) ends on the state of the run and of every charger, not on a bare timeout."""
    c2 = [FaultEntry(fault="C2", charger="A-003", connector=1, at=5, params=TAG)]
    with pytest.raises(AssertionError) as failure:
        await _run(c2, tmp_path, drivers=True, only=HARNESS_FLEET, run_within=0.05)
    message = str(failure.value)
    assert "the run used up its 0.05 s budget" in message
    for part in ("s of wall time", "settled() evaluations", "virtual time", "next deadline"):
        assert part in message, part
    assert all(f"  {charger}: link=" in message for charger in HARNESS_FLEET)


# --- Ground truth stays hidden -------------------------------------------------------------------

# The patterns live in ground_truth_guard.py, shared with the agent's own guard tests.
_FAULT_IDS = FAULT_IDS
_ENGINE_WORDS = ENGINE_WORDS


def _spec_texts() -> list[str]:
    texts = []
    for fault in FAULTS.values():
        spec = fault.spec
        texts += [spec.name, spec.cause, spec.symptoms, spec.minimal_fix, spec.verification]
    return texts


def test_the_guard_patterns_ignore_ocpp_vocabulary() -> None:
    ocpp = '{"status": "Faulted", "errorCode": "ConnectorLockFailure", "id": "a1b5c3"}'
    assert not _FAULT_IDS.search(ocpp) and not _ENGINE_WORDS.search(ocpp)
    assert _FAULT_IDS.search("fault B5 on A-002") and _ENGINE_WORDS.search("injected at")


@pytest.mark.parametrize(
    ("faults", "symptoms"),
    [
        (ALL_FAULTS, ['"Faulted"', "ConnectorLockFailure", '"Unavailable"']),
        (PART_2A_FAULTS, ['"Faulted"', "GroundFailure", '"Preparing"', '"Charging"']),
        (PART_2B_FAULTS, ['"Finishing"', '"Unavailable"', '"network_drop"', "busy_connector"]),
    ],
    ids=["part1", "2a", "2b"],
)
async def test_agent_visible_surfaces_carry_no_ground_truth(
    tmp_path: Path, faults: list[FaultEntry], symptoms: list[str]
) -> None:
    """The CSMS registry, the JSONL log, the standard sheet and the maintenance schedule:
    what the agent may see."""
    run = await _run(faults, tmp_path)
    visible = "\n".join(run["visible"])

    # The schedule holds exactly the windows the scenario booked (B5, N2), and nothing else
    # about them than when, where, and a neutral note.
    booked = sorted(
        (f["charger"], f["connector"], datetime.fromisoformat(f["first_boot_at"])
         + timedelta(seconds=f["after_first_boot_s"]), MAINTENANCE_NOTE)
        for f in run["truth"]["faults"] if f["fault"] in ("B5", "N2")
    )  # fmt: skip
    windows = sorted((w.charger_id, w.connector_id, w.start, w.note) for w in run["windows"])
    assert windows == booked

    # The symptoms are there for the agent to find...
    for symptom in symptoms:
        assert symptom in visible, symptom
    # ...but nothing says which fault it is, or that anything was planted.
    assert _FAULT_IDS.findall(visible) == []
    assert _ENGINE_WORDS.findall(visible) == []
    assert SCENARIO_NAME not in visible
    for text in _spec_texts():
        assert text.lower() not in visible.lower(), text


def test_escalation_families_carry_no_ground_truth() -> None:
    """Escalations are written to the JSONL log, which the agent reads: their vocabulary
    must not name the catalog."""
    for family in EscalationFamily:
        assert not _FAULT_IDS.search(family.value), family
        assert not _ENGINE_WORDS.search(family.value), family


RUNBOOKS = sorted((Path(__file__).parent.parent / "docs" / "runbooks").glob("*.md"))


def test_the_runbooks_are_there() -> None:
    """A glob that finds nothing would make the guard below pass on nothing."""
    assert len(RUNBOOKS) >= 8, [path.name for path in RUNBOOKS]


@pytest.mark.parametrize("runbook", RUNBOOKS, ids=lambda path: path.stem)
def test_runbooks_carry_no_ground_truth(runbook: Path) -> None:
    """The agent reads the operator runbooks (docs/runbooks/) through a tool: written by
    symptom, they must not name a catalog id, nor say that anything is planted. (Spec texts
    are not compared, unlike for the CSMS surfaces: a runbook is named after a symptom,
    and so are some catalog entries, e.g. "Connector stuck in Preparing".)"""
    text = runbook.read_text(encoding="utf-8")
    assert _FAULT_IDS.findall(text) == []
    assert _ENGINE_WORDS.findall(text) == []


# --- Quiet charger (N1) -------------------------------------------------------------------------


def test_quiet_chargers_get_no_drivers() -> None:
    time = ManualTime()
    usage = Usage(
        mean_idle_minutes=3,
        charge_minutes=MinMax(min=1, max=6),
        driver_stop_share=0.5,
        stay_after_stop_minutes=MinMax(min=0, max=1),
        refused_tag_share=0,
    )
    fleet = _fleet().model_copy(update={"usage": usage})
    tags = TagPool(accepted=("TAG-OK",), refused=())
    members = build_fleet(
        fleet, "ws://unused", now=time, sleep=time.sleep, tags=tags, quiet={"A-003"}
    )
    drivers = {m.charger.id: len(m.drivers) for m in members}
    assert drivers == {"A-001": 2, "A-002": 2, "A-003": 0, "B-001": 1}


def test_only_keeps_a_subset_with_the_same_seeds() -> None:
    time = ManualTime()

    def delays(members: list[FleetMember]) -> dict[str, float]:
        return {m.charger.id: m.startup_delay for m in members}

    every = delays(build_fleet(_fleet(), "ws://unused", now=time, sleep=time.sleep))
    some = delays(
        build_fleet(_fleet(), "ws://unused", now=time, sleep=time.sleep, only={"A-002", "B-001"})
    )
    assert some == {"A-002": every["A-002"], "B-001": every["B-001"]}


# --- CLI: --scenario -----------------------------------------------------------------------------

CLI_FLEET = """
seed: 3
heartbeat_interval: 30
startup_jitter_seconds: 0.2
templates:
  - {id_prefix: CLI-, vendor: V, model: M, connectors: 2, count: 2, current: AC}
"""

CLI_SCENARIO = """
name: cli-test
seed: 5
fleet: fleet.yaml
faults:
  - {fault: B5, charger: CLI-001, connector: 1, at: 0.5}
  - {fault: N1, charger: CLI-002}
"""


def _ignore_sigint() -> None:
    """In the child, before exec: what `command &` does in a non-interactive shell (POSIX:
    background jobs ignore SIGINT). Python then never turns SIGINT into KeyboardInterrupt."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


@pytest.mark.timeout(60)  # a real process: up to 15 s + 1 s + 15 s of its own bounds
@pytest.mark.parametrize("stop", ["ctrl-c", "duration"])
async def test_cli_scenario_writes_the_ground_truth_on_exit(tmp_path: Path, stop: str) -> None:
    """Stopped by Ctrl+C, or by --duration. The second one starts like a background job,
    SIGINT ignored: that is how a scripted run once went on for 13 minutes. Its early SIGINT
    must change nothing, and --duration must still end the run cleanly."""
    (tmp_path / "fleet.yaml").write_text(CLI_FLEET)
    (tmp_path / "scenario.yaml").write_text(CLI_SCENARIO)
    by_duration = stop == "duration"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "ocpp_ops.fleet",
        "--scenario",
        str(tmp_path / "scenario.yaml"),
        "--port",
        "0",
        "--id-tags",
        str(DEFAULT_ID_TAGS),
        "--log-dir",
        str(tmp_path / "logs"),
        "--ground-truth-dir",
        str(tmp_path / "truth"),
        *(["--duration", "6"] if by_duration else []),
        stdout=asyncio.subprocess.PIPE,  # not a terminal: one summary line per second
        stderr=asyncio.subprocess.PIPE,
        preexec_fn=_ignore_sigint if by_duration else None,
    )
    assert process.stdout is not None and process.stderr is not None
    try:
        async with asyncio.timeout(15):
            while "1 Unavailable" not in (await process.stdout.readline()).decode():
                pass
        process.send_signal(signal.SIGINT)
        if by_duration:
            with suppress(TimeoutError):
                async with asyncio.timeout(1):
                    await process.wait()
            assert process.returncode is None, "SIGINT should be ignored, as for a & job"
        async with asyncio.timeout(15):
            await process.wait()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    stderr = (await process.stderr.read()).decode()
    assert process.returncode == 0, stderr

    [path] = (tmp_path / "truth").glob("cli-test-*.json")
    assert f"Ground truth: {path}" in stderr
    truth = json.loads(path.read_text())
    assert truth["seed"] == 5
    b5, n1 = truth["faults"]
    assert (b5["fault"], b5["charger"], b5["connector"]) == ("B5", "CLI-001", 1)
    assert b5["injected_at"] is not None
    # A run of seconds: its maintenance window is still running, so nothing to see yet.
    assert (b5["symptom_at"], b5["outcome"]["result"]) == (None, Result.NO_SYMPTOM)
    assert n1["outcome"]["result"] == Result.NO_ACTION_CORRECT
    # Kept apart from the logs.
    assert not list((tmp_path / "logs").glob("*.json"))
    # A clean stop either way: each charger closed with 1001 while the CSMS was still up.
    [log_file] = (tmp_path / "logs").glob("csms-*.jsonl")
    closes = {r.charger_id: r.payload["close_code"] for r in read_log(log_file)
              if r.message_type == "DISCONNECTED"}  # fmt: skip
    assert closes == {"CLI-001": 1001, "CLI-002": 1001}


async def test_duration_only_swallows_its_own_deadline() -> None:
    async def forever() -> None:
        await asyncio.Event().wait()

    async def times_out_inside() -> None:
        raise TimeoutError("inside the run")

    await _for_at_most(forever(), 0.05)  # returns: the planned end
    with pytest.raises(TimeoutError, match="inside the run"):
        await _for_at_most(times_out_inside(), 10)


def test_duration_must_be_positive(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--duration", "0"])
    assert "must be more than 0 seconds" in capsys.readouterr().err


def test_cli_scenario_needs_the_embedded_csms(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="--scenario needs the embedded CSMS"):
        main(["--scenario", str(tmp_path / "s.yaml"), "--csms-url", "ws://localhost:1"])
