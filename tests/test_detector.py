"""The detector: each symptom rule on a registry built by hand, then the detector with the
incident log (open, suppress, reopen), and a healthy busy fleet that must raise nothing."""

import asyncio
from dataclasses import fields
from datetime import timedelta
from pathlib import Path

import pytest
from ocpp.v16.enums import AuthorizationStatus, Reason
from ocpp.v16.enums import ChargePointErrorCode as E
from ocpp.v16.enums import ChargePointStatus as S

from fakes import HEARTBEAT_INTERVAL, running_csms, wait_until
from ocpp_ops.agent.detector import Detection, Detector, Observed, detect
from ocpp_ops.agent.incidents import Closure, Event, Incident, IncidentLog, Status, Symptom
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.csms.registry import ENERGY_REGISTER, POWER, MeterReading, Registry, SampledValue
from ocpp_ops.fleet.config import ChargerSpec, load_fleet
from ocpp_ops.fleet.reference import standard_sheet
from ocpp_ops.fleet.status_rows import rows_from_registry
from ocpp_ops.virtual_time import FakeClock, ManualTime

# Reused as they are: the fleet-with-drivers harness of the usage tests.
from test_usage import _build, _fleet, _quiet, _running_fleet

ROOT = Path(__file__).parent.parent
CP = ChargerSpec(id="CP_1", vendor="V", model="M", connectors=2, max_power_w=11_000)
SAMPLE = 10  # the sheet's MeterValueSampleInterval in these tests
SHEET = standard_sheet(2, HEARTBEAT_INTERVAL, {"MeterValueSampleInterval": str(SAMPLE)})
TIMEOUT = int(SHEET["ConnectionTimeOut"])  # 60 s
T = Thresholds.rb00()
AGENT = "agent:test"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def registry(clock: FakeClock) -> Registry:
    """CP_1: connected, booted, every connector Available."""
    registry = Registry(clock)
    registry.connect("CP_1")
    registry.record_boot("CP_1", "V", "M")
    for connector_id in range(CP.connectors + 1):
        registry.record_status("CP_1", connector_id, S.available, E.no_error)
    return registry


def _found(
    registry: Registry, clock: FakeClock, thresholds: Thresholds = T, heartbeat_interval: int = 0
) -> list[Detection]:
    """One pure pass. Heartbeats off unless asked: most rules are about something else."""
    rows = rows_from_registry([CP], registry, heartbeat_interval)
    states = {state.id: state for state in registry.all()}
    seen = Observed(clock(), rows, states, {"CP_1": SHEET}, {}, {})
    return detect(seen, thresholds)


def _keys(found: list[Detection]) -> list[tuple[str, int | None, Symptom]]:
    return [detection.key for detection in found]


def _reading(clock: FakeClock, register: int | None, power: int | None = 11_000) -> MeterReading:
    values = []
    if register is not None:
        values.append(SampledValue(value=str(register), measurand=ENERGY_REGISTER, unit="Wh"))
    if power is not None:
        values.append(SampledValue(value=str(power), measurand=POWER, unit="W"))
    return MeterReading(timestamp=clock(), sampled_values=values)


def _charging(registry: Registry, clock: FakeClock, connector_id: int = 1) -> int:
    registry.record_status("CP_1", connector_id, S.charging, E.no_error)
    return registry.start_transaction(
        "CP_1", connector_id, "TAG-OK", AuthorizationStatus.accepted, 0, clock()
    )


# --- Thresholds ---------------------------------------------------------------------------


def test_the_defaults_are_the_general_runbook_s_table() -> None:
    assert (T.preparing_timeouts, T.finishing_s, T.unavailable_s) == (2, 300, 600)
    assert (T.meter_silence_intervals, T.frozen_samples) == (2, 3)
    assert (T.flapping_episodes, T.flapping_window_s) == (2, 1800)
    table = (ROOT / "docs/runbooks/RB-00-general-rules.md").read_text(encoding="utf-8")
    for phrase in (
        "More than 2 × the standard sheet's ConnectionTimeOut",
        "More than 5 minutes with no active transaction",
        "More than 10 minutes after the end of its maintenance window",
        "At least 2 Faulted episodes on the same connector within 30 minutes",
        "unchanged over 3 consecutive samples",
    ):
        assert phrase in table, phrase


def test_the_demo_values_are_above_the_default_fleet_s_normal_delays() -> None:
    demo = Thresholds.demo()
    usage = load_fleet(ROOT / "fleet.yaml").usage
    assert usage is not None
    # A driver may stay plugged in that long after stopping: Finishing is then normal.
    assert demo.finishing_s > usage.stay_after_stop_minutes.max * 60
    assert demo.unavailable_s < T.unavailable_s and demo.offline_grace_s < T.offline_grace_s
    # After a window: the runbooks' 10 minutes, or 30 s in a run of minutes.
    assert (T.unavailable_after_window_s, demo.unavailable_after_window_s) == (600, 30)


# --- Rules --------------------------------------------------------------------------------


def test_a_healthy_charger_has_no_symptom(registry: Registry, clock: FakeClock) -> None:
    clock.advance(3600)
    assert _found(registry, clock) == []


def test_heartbeat_late_is_attention_s_rule(registry: Registry, clock: FakeClock) -> None:
    registry.record_heartbeat("CP_1")
    clock.advance(2 * HEARTBEAT_INTERVAL)
    assert _found(registry, clock, heartbeat_interval=HEARTBEAT_INTERVAL) == []
    clock.advance(1)
    [late] = _found(registry, clock, heartbeat_interval=HEARTBEAT_INTERVAL)
    assert late.key == ("CP_1", None, Symptom.HEARTBEAT)
    assert late.detail == "last heartbeat 85 s ago (interval 42 s)"
    assert late.threshold == "no Heartbeat for more than 2 x the interval"


def test_faulted_is_flagged_at_once_with_its_connector_and_code(
    registry: Registry, clock: FakeClock
) -> None:
    registry.record_status("CP_1", 2, S.faulted, E.ground_failure)
    [faulted] = _found(registry, clock)
    assert faulted.key == ("CP_1", 2, Symptom.FAULTED)
    assert faulted.detail == "connector 2 Faulted (GroundFailure)"
    assert faulted.evidence == {"status": "Faulted", "error_code": "GroundFailure"}


def test_preparing_longer_than_twice_the_sheet_s_timeout(
    registry: Registry, clock: FakeClock
) -> None:
    registry.record_status("CP_1", 1, S.preparing, E.no_error)
    clock.advance(2 * TIMEOUT)
    assert _found(registry, clock) == []
    clock.advance(1)
    [stuck] = _found(registry, clock)
    assert stuck.key == ("CP_1", 1, Symptom.STUCK)
    assert stuck.detail == "connector 1 Preparing for 121 s"
    assert stuck.threshold == (
        "Preparing for more than 2 x the standard sheet's ConnectionTimeOut (60 s)"
    )


@pytest.mark.parametrize("code", [E.connector_lock_failure, E.no_error])
def test_finishing_long_after_the_transaction_ended(
    registry: Registry, clock: FakeClock, code: E
) -> None:
    """The error code is in the evidence: it is what tells a lock that did not release
    from a cable left on the vehicle. The detector does not tell them apart."""
    registry.record_status("CP_1", 1, S.finishing, code)
    clock.advance(T.finishing_s)
    assert _found(registry, clock) == []
    clock.advance(1)
    [stuck] = _found(registry, clock)
    assert stuck.key == ("CP_1", 1, Symptom.STUCK)
    assert stuck.evidence == {"status": "Finishing", "error_code": code.value, "for_s": 301}


def test_unavailable_for_long_per_connector_or_the_whole_charger(
    registry: Registry, clock: FakeClock
) -> None:
    registry.record_status("CP_1", 2, S.unavailable, E.no_error)
    clock.advance(T.unavailable_s + 1)
    [one] = _found(registry, clock)
    assert (one.key, one.detail) == (
        ("CP_1", 2, Symptom.UNAVAILABLE),
        "connector 2 Unavailable for 601 s",
    )
    # The whole charger: one detection (connector 0), not one per connector as well.
    for connector_id in (0, 1):
        registry.record_status("CP_1", connector_id, S.unavailable, E.no_error)
    clock.advance(T.unavailable_s + 1)
    [whole] = _found(registry, clock)
    assert (whole.key, whole.detail) == (
        ("CP_1", 0, Symptom.UNAVAILABLE),
        "the whole charger Unavailable for 601 s",
    )


def test_the_detector_cannot_see_the_maintenance_schedule() -> None:
    """A long Unavailable is flagged even inside a maintenance window: planned work must
    reach whoever works incidents, who has the schedule. So nothing the detector looks at
    carries it."""
    assert not any(
        "maintenance" in field.name or "window" in field.name for field in fields(Observed)
    )


def test_an_offline_charger_says_nothing_about_its_connectors(
    registry: Registry, clock: FakeClock
) -> None:
    registry.record_status("CP_1", 1, S.faulted, E.ground_failure)
    registry.disconnect("CP_1", registry.connect("CP_1"))
    clock.advance(3600)
    # Not even "offline": that needs to know since when (the Detector's memory, below).
    assert _found(registry, clock) == []


def test_two_active_transactions_on_one_connector(registry: Registry, clock: FakeClock) -> None:
    first = _charging(registry, clock)
    second = _charging(registry, clock)
    [anomaly] = _found(registry, clock)
    assert anomaly.key == ("CP_1", 1, Symptom.TRANSACTION)
    assert anomaly.detail == "2 active transactions on connector 1"
    assert anomaly.evidence == {"transactions": [first, second]}


def test_an_active_transaction_on_a_connector_that_is_not_charging(
    registry: Registry, clock: FakeClock
) -> None:
    transaction = _charging(registry, clock)
    registry.record_status("CP_1", 1, S.finishing, E.no_error)
    registry.record_status("CP_1", 1, S.available, E.no_error)
    clock.advance(T.orphan_transaction_s)
    assert _found(registry, clock) == []  # its StopTransaction may still arrive
    clock.advance(1)
    [anomaly] = _found(registry, clock)
    assert anomaly.key == ("CP_1", 1, Symptom.TRANSACTION)
    assert anomaly.detail == (
        f"transaction {transaction} is active, connector 1 has been Available for 301 s"
    )
    # Once the stop arrives, nothing is left.
    registry.stop_transaction("CP_1", transaction, 500, clock(), Reason.local)
    assert _found(registry, clock) == []


def test_no_meter_values_for_twice_the_sheet_s_interval(
    registry: Registry, clock: FakeClock
) -> None:
    transaction = _charging(registry, clock)
    clock.advance(2 * SAMPLE)
    assert _found(registry, clock) == []
    clock.advance(1)
    [silent] = _found(registry, clock)
    assert silent.key == ("CP_1", 1, Symptom.METER)
    assert silent.detail == f"transaction {transaction} on connector 1: no MeterValues for 21 s"
    # A sample arrives: quiet again, until the next silence.
    registry.record_meter_value("CP_1", 1, _reading(clock, 60), transaction)
    assert _found(registry, clock) == []


def test_a_sample_without_the_energy_register(registry: Registry, clock: FakeClock) -> None:
    transaction = _charging(registry, clock)
    registry.record_meter_value("CP_1", 1, _reading(clock, None), transaction)
    [missing] = _found(registry, clock)
    assert missing.detail == (
        f"transaction {transaction} on connector 1: MeterValues without the energy register"
    )


# --- The detector: memory between passes, and the incident log ----------------------------


@pytest.fixture
def raised() -> list[Incident]:
    return []


@pytest.fixture
def log(tmp_path: Path, clock: FakeClock) -> IncidentLog:
    return IncidentLog(tmp_path / "incidents.jsonl", clock)


def _detector(
    registry: Registry,
    clock: FakeClock,
    log: IncidentLog,
    raised: list[Incident],
    thresholds: Thresholds = T,
) -> Detector:
    async def never(seconds: float) -> None:
        raise AssertionError("check() is called by hand in these tests")

    return Detector(
        [CP], registry, 0, {"CP_1": SHEET}, log, thresholds, clock, never, raised.append
    )


def test_offline_longer_than_the_grace_period(
    registry: Registry, clock: FakeClock, log: IncidentLog, raised: list[Incident]
) -> None:
    detector = _detector(registry, clock, log, raised)
    registry.disconnect("CP_1", registry.connect("CP_1"))
    assert detector.check() == []  # first seen offline now
    clock.advance(T.offline_grace_s)
    assert detector.check() == []  # a short outage is normal
    clock.advance(1)
    [incident] = detector.check()
    assert incident.key == ("CP_1", None, Symptom.HEARTBEAT)
    assert incident.events[0].details["detail"] == "offline for 301 s"
    # Back online, and seen so: the count starts again at the next outage.
    registry.connect("CP_1")
    registry.record_boot("CP_1", "V", "M")
    assert detector.check() == [] and not detector.present(incident.key)
    log.close(incident.id, AGENT, Closure.RESOLVED, "reconnected")
    registry.disconnect("CP_1", registry.connect("CP_1"))
    clock.advance(T.offline_grace_s)
    assert detector.check() == []


def test_a_register_that_does_not_move_while_power_is_drawn(
    registry: Registry, clock: FakeClock, log: IncidentLog, raised: list[Incident]
) -> None:
    detector = _detector(registry, clock, log, raised)
    transaction = _charging(registry, clock)
    for _ in range(T.frozen_samples - 1):
        clock.advance(SAMPLE)
        registry.record_meter_value("CP_1", 1, _reading(clock, 500), transaction)
        assert detector.check() == []  # not yet 3 samples
    clock.advance(SAMPLE)
    registry.record_meter_value("CP_1", 1, _reading(clock, 500), transaction)
    [incident] = detector.check()
    assert incident.key == ("CP_1", 1, Symptom.METER)
    assert incident.events[0].details["detail"] == (
        f"transaction {transaction} on connector 1: energy register unchanged at 500 Wh "
        "over 3 samples, power 11000 W"
    )


@pytest.mark.parametrize(
    ("status", "registers", "power"),
    [
        (S.charging, [100, 200, 300], 11_000),  # counting normally
        (S.suspended_ev, [500, 500, 500], 0),  # the vehicle paused: flat is normal
        (S.charging, [500, 500, 500], 0),  # no power drawn: nothing to count
    ],
    ids=["increasing", "suspended", "no power"],
)
def test_a_flat_or_moving_register_that_is_normal(
    registry: Registry,
    clock: FakeClock,
    log: IncidentLog,
    raised: list[Incident],
    status: S,
    registers: list[int],
    power: int,
) -> None:
    detector = _detector(registry, clock, log, raised)
    transaction = _charging(registry, clock)
    registry.record_status("CP_1", 1, status, E.no_error)
    for register in registers:
        clock.advance(SAMPLE)
        registry.record_meter_value("CP_1", 1, _reading(clock, register, power), transaction)
        assert detector.check() == []


def test_an_incident_is_opened_once_and_handed_over(
    registry: Registry, clock: FakeClock, log: IncidentLog, raised: list[Incident]
) -> None:
    detector = _detector(registry, clock, log, raised)
    registry.record_status("CP_1", 2, S.faulted, E.ground_failure)
    [incident] = detector.check()

    assert raised == [incident] and incident.status == Status.OPEN
    assert incident.events[0].details == {
        "symptom": "connector faulted",
        "detail": "connector 2 Faulted (GroundFailure)",
        "evidence": {"status": "Faulted", "error_code": "GroundFailure"},
        "threshold": "any Faulted status",
    }
    assert detector.present(incident.key)
    # Somebody is on it: the next passes raise nothing more.
    clock.advance(60)
    assert detector.check() == [] and raised == [incident]


def test_resolved_but_still_there_reopens_the_same_incident(
    registry: Registry, clock: FakeClock, log: IncidentLog, raised: list[Incident]
) -> None:
    detector = _detector(registry, clock, log, raised)
    registry.record_status("CP_1", 2, S.faulted, E.connector_lock_failure)
    [incident] = detector.check()
    log.close(incident.id, AGENT, Closure.RESOLVED, "reset done")
    clock.advance(30)

    assert detector.check() == [incident]  # the same one
    assert incident.status == Status.OPEN and len(log.incidents()) == 1
    assert incident.events[-1].details == {
        "reason": "connector 2 Faulted (ConnectorLockFailure)",
        "previous_outcome": "resolved",
    }
    assert raised == [incident, incident]


def test_escalated_each_new_episode_is_evidence_while_the_escalation_stands(
    registry: Registry, clock: FakeClock, log: IncidentLog, raised: list[Incident]
) -> None:
    detector = _detector(registry, clock, log, raised)
    registry.record_status("CP_1", 2, S.faulted, E.ground_failure)
    [incident] = detector.check()
    log.escalate(incident.id, AGENT, "connector hardware failure", "GroundFailure")
    log.close(incident.id, AGENT, Closure.ESCALATED, "technician needed")

    clock.advance(1800)
    assert detector.check() == []  # a technician has it

    def episode(minutes_later: float) -> list[Incident]:
        """It goes away, then comes back."""
        registry.record_status("CP_1", 2, S.available, E.no_error)
        assert detector.check() == [] and not detector.present(incident.key)
        clock.advance(minutes_later * 60)
        registry.record_status("CP_1", 2, S.faulted, E.ground_failure)
        return detector.check()

    # Within the hour: each new episode is one more line of evidence on the incident, and
    # nobody is woken up. While an episode lasts, nothing more is written.
    assert episode(5) == [] and episode(5) == []
    clock.advance(60)
    assert detector.check() == []
    seen = [e for e in incident.events if e.event == Event.SYMPTOM_SEEN]
    assert [e.details["detail"] for e in seen] == ["connector 2 Faulted (GroundFailure)"] * 2
    assert incident.status == Status.CLOSED and raised == [incident]
    # More than an hour after the escalation: the escalation still stands (nobody has
    # come), so a new episode is still evidence, not a recurrence.
    assert episode(20) == [] and episode(120) == []
    assert len([e for e in incident.events if e.event == Event.SYMPTOM_SEEN]) == 4
    assert incident.status == Status.CLOSED and raised == [incident]


def _taken_out(log: IncidentLog, incident: Incident, connector_id: int, answer: str) -> None:
    """An availability change as the operations record it (out of service)."""
    log.record(
        incident.id,
        Event.ACTION_APPLIED,
        AGENT,
        action="change_availability",
        parameters={"in_service": False, "connector_id": connector_id},
        answer=answer,
    )


@pytest.mark.parametrize("on_connector", [2, 0], ids=["the connector", "the whole charger"])
@pytest.mark.parametrize("closed", [False, True], ids=["still worked", "closed as escalated"])
def test_a_connector_taken_out_of_service_under_an_escalation_is_not_raised(
    registry: Registry,
    clock: FakeClock,
    log: IncidentLog,
    raised: list[Incident],
    on_connector: int,
    closed: bool,
) -> None:
    """A broken meter on connector 2: escalated, and the connector taken out of service
    so that no session runs uncounted. Unavailable is then that order carried out: no
    second incident, as long as the escalation stands."""
    detector = _detector(registry, clock, log, raised)
    meter = log.open(("CP_1", 2, Symptom.METER), "register frozen", {}, "a rule")
    log.escalate(meter.id, AGENT, "meter failure", "the register does not move")
    _taken_out(log, meter, on_connector, "Scheduled")
    if closed:
        log.close(meter.id, AGENT, Closure.ESCALATED, "technician needed")
    registry.record_status("CP_1", 2, S.unavailable, E.no_error)
    clock.advance(T.unavailable_s + 1)

    assert detector.check() == [] and raised == []
    assert detector.present(("CP_1", 2, Symptom.UNAVAILABLE))  # seen, and expected
    # The other connector going Unavailable is nobody's order, unless the whole charger
    # was taken out.
    registry.record_status("CP_1", 1, S.unavailable, E.no_error)
    clock.advance(T.unavailable_s + 1)
    assert [i.key for i in detector.check()] == (
        [] if on_connector == 0 else [("CP_1", 1, Symptom.UNAVAILABLE)]
    )


@pytest.mark.parametrize(
    "what",
    ["no escalation", "rejected", "another connector", "put back since", "concluded otherwise"],
)
def test_an_unavailable_connector_nobody_s_escalation_explains_is_raised(
    registry: Registry, clock: FakeClock, log: IncidentLog, raised: list[Incident], what: str
) -> None:
    detector = _detector(registry, clock, log, raised)
    meter = log.open(("CP_1", 2, Symptom.METER), "register frozen", {}, "a rule")
    if what != "no escalation":
        log.escalate(meter.id, AGENT, "meter failure", "the register does not move")
    _taken_out(log, meter, 1 if what == "another connector" else 2, (
        "Rejected" if what == "rejected" else "Accepted"
    ))  # fmt: skip
    if what == "put back since":
        log.record(
            meter.id,
            Event.ACTION_APPLIED,
            AGENT,
            action="change_availability",
            parameters={"in_service": True, "connector_id": 2},
            answer="Accepted",
        )
    if what == "concluded otherwise":
        # Escalated, then back and closed as resolved: nobody holds it out any more.
        log.close(meter.id, AGENT, Closure.ESCALATED, "technician needed")
        log.reopen(meter.id, "frozen again")
        log.close(meter.id, AGENT, Closure.RESOLVED, "the meter was replaced")
    registry.record_status("CP_1", 2, S.unavailable, E.no_error)
    clock.advance(T.unavailable_s + 1)

    [incident] = detector.check()
    assert incident.key == ("CP_1", 2, Symptom.UNAVAILABLE) and raised == [incident]


def test_no_action_needed_is_looked_at_again_when_the_follow_up_is_due(
    registry: Registry, clock: FakeClock, log: IncidentLog, raised: list[Incident]
) -> None:
    """Planned work: closed with "look again when the window ends". Still Unavailable then:
    the same incident comes back, now with a reason to act."""
    detector = _detector(registry, clock, log, raised, Thresholds.demo())
    registry.record_status("CP_1", 2, S.unavailable, E.no_error)
    clock.advance(121)
    [incident] = detector.check()
    log.close(incident.id, AGENT, Closure.NO_ACTION_NEEDED, "window running", timedelta(minutes=30))

    clock.advance(29 * 60)
    assert detector.check() == []
    clock.advance(60)
    assert detector.check() == [incident]
    assert incident.events[-1].details == {
        "reason": "connector 2 Unavailable for 1921 s",
        "previous_outcome": "no action needed",
    }


def test_another_connector_or_family_is_another_incident(
    registry: Registry, clock: FakeClock, log: IncidentLog, raised: list[Incident]
) -> None:
    detector = _detector(registry, clock, log, raised)
    registry.record_status("CP_1", 1, S.faulted, E.ground_failure)
    registry.record_status("CP_1", 2, S.faulted, E.ground_failure)
    first, second = detector.check()
    assert (first.id, second.id) == ("INC-0001", "INC-0002")
    assert (first.connector_id, second.connector_id) == (1, 2)


async def test_run_looks_every_period(
    registry: Registry, log: IncidentLog, raised: list[Incident]
) -> None:
    time = ManualTime()
    registry.record_status("CP_1", 2, S.faulted, E.ground_failure)
    detector = Detector([CP], registry, 0, {"CP_1": SHEET}, log, T, time, time.sleep, raised.append)
    task = asyncio.create_task(detector.run())
    await wait_until(lambda: time.sleeper_count > 0)
    assert len(raised) == 1  # the first look, at once
    assert time.advance_to_next() == T.period_s
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# --- A healthy, busy fleet raises nothing -------------------------------------------------


async def test_a_busy_fleet_with_nothing_wrong_opens_no_incident(tmp_path: Path) -> None:
    """Drivers come and go with the default fleet's own delays (fleet.yaml's `usage`): with
    the demo thresholds, 30 minutes of normal sessions must not look like a problem."""
    time = ManualTime()
    usage = load_fleet(ROOT / "fleet.yaml").usage
    fleet = _fleet(7, False).model_copy(update={"usage": usage})
    raised: list[Incident] = []
    async with running_csms(time, tmp_path / "csms.jsonl") as csms:
        members = _build(fleet, csms.url, time)
        chargers = [m.charger for m in members]
        drivers = sum(len(m.drivers) for m in members)
        with IncidentLog(tmp_path / "incidents.jsonl", time) as log:
            sheets = {
                spec.id: standard_sheet(spec.connectors, HEARTBEAT_INTERVAL, fleet.charger_config)
                for spec in fleet.chargers()
            }
            detector = Detector(
                fleet.chargers(),
                csms.registry,
                HEARTBEAT_INTERVAL,  # what the test CSMS imposes at boot
                sheets,
                log,
                Thresholds.demo(),
                time,
                time.sleep,
                raised.append,
            )
            async with _running_fleet(members, time, csms):
                until = time() + timedelta(minutes=30)
                while (deadline := time.next_deadline) is not None and deadline <= until:
                    time.advance_to_next()
                    await wait_until(lambda: _quiet(time, chargers, drivers))
                    detector.check()  # at every step: denser than every 5 s
                sessions = sum(len(state.finished_transactions) for state in csms.registry.all())
    assert [(i.key, i.events[0].details["detail"]) for i in raised] == []
    assert sessions >= 5  # and it was busy
