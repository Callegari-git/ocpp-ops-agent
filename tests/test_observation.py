"""Each problem's observation time (`Fault.observe_s`), checked on a run nobody works:
with RB-00's thresholds and the default fleet's settings, monitoring has opened an incident
for every problem at most that long after its symptom showed, and none for the normal
situations that cross no threshold."""

import json
from pathlib import Path
from typing import Any

from fakes import ACCEPTED_TAG, TEST_AUTHORIZATION
from ocpp_ops.agent.incidents import Event, read_incident_log
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.eval.run import run_scenario
from ocpp_ops.faults.catalog import FAULTS
from ocpp_ops.faults.scenario import load_scenario

# The settings of fleet.yaml that the observation times depend on (a Heartbeat every 30 s,
# a meter sample every 10 s, ConnectionTimeOut left at 60 s) and its drivers, on 22 chargers.
FLEET = """
seed: 1
heartbeat_interval: 30
startup_jitter_seconds: 10
templates:
  - {id_prefix: T-, vendor: V, model: M, connectors: 2, count: 22, current: AC}
charger_config:
  MeterValueSampleInterval: 10
usage:
  mean_idle_minutes: 3
  charge_minutes: {min: 1, max: 6}
  driver_stop_share: 0.6
  stay_after_stop_minutes: {min: 0.2, max: 1}
  refused_tag_share: 0.1
  tag_first_share: 0.3
"""
# One of each, on a charger of its own, 60 s after its boot. B5's maintenance window is
# shortened to 3 minutes so that the run can see it end.
CHARGER_LEVEL = ("A1", "A2", "A4", "A5", "C3", "C4", "N1")
PARAMS: dict[str, dict[str, Any]] = {"B5": {"window_minutes": 3}}
MINUTES = 30


def _scenario() -> str:
    lines = ["name: one-of-each", "seed: 3", "fleet: fleet.yaml", "faults:"]
    for number, (fault_id, fault) in enumerate(FAULTS.items(), start=1):
        params = dict(PARAMS.get(fault_id, {}))
        if "id_tag" in fault.required_params:
            params["id_tag"] = ACCEPTED_TAG
        entry: dict[str, Any] = {"fault": fault_id, "charger": f"T-{number:03d}", "at": 60}
        if fault_id not in CHARGER_LEVEL:
            entry["connector"] = 1
        if params:
            entry["params"] = params
        lines.append(f"  - {json.dumps(entry)}")  # JSON is YAML
    return "\n".join(lines) + "\n"


def test_monitoring_raises_each_problem_within_its_observation_time(tmp_path: Path) -> None:
    (tmp_path / "fleet.yaml").write_text(FLEET)
    scenario_file = tmp_path / "one-of-each.yaml"
    scenario_file.write_text(_scenario())
    folder = tmp_path / "run"
    run_scenario(
        load_scenario(scenario_file),
        TEST_AUTHORIZATION,
        folder,
        thresholds=Thresholds.rb00(),
        virtual_seconds=MINUTES * 60,
    )

    faults = json.loads((folder / "result.json").read_text())["faults"]
    assert {fault["fault"] for fault in faults} == set(FAULTS)
    late, noisy = {}, {}
    for fault in faults:
        fault_id, outcome, limit = fault["fault"], fault["outcome"], fault["observe_s"]
        assert fault["symptom_at"] is not None, f"{fault_id} never showed"
        raised = outcome["detected_after_s"]
        if limit is None:
            if raised is not None:
                noisy[fault_id] = raised  # a normal situation that opened an incident
        elif raised is None or raised > limit:
            late[fault_id] = (raised, limit)
        else:
            assert outcome["watched_long_enough"], fault_id  # the run is long enough to say
    assert late == {}, "raised later than their observation time (or never): (seen, limit)"
    assert noisy == {}, "normal situations for which an incident was opened"
    # B5 was raised while it was still planned work (before it counted as forgotten).
    [b5] = [fault for fault in faults if fault["fault"] == "B5"]
    assert b5["outcome"]["detected_after_s"] < 0

    # What monitoring raised for each is among the symptom families its catalog entry
    # names (the scenario generator relies on them to keep two problems apart).
    opened = {
        event.incident_id: event.details["symptom"]
        for event in read_incident_log(folder / "incidents.jsonl")
        if event.event == Event.OPENED
    }
    raised_as = {}
    for fault in faults:
        seen = {opened[incident] for incident in fault["outcome"]["incidents"]["incidents"]}
        assert seen <= FAULTS[fault["fault"]].raises, (fault["fault"], seen)
        assert bool(seen) == (fault["observe_s"] is not None), fault["fault"]
        raised_as[fault["fault"]] = seen
    # The two held-out types are raised by the rules written for the others: nothing was
    # added to monitoring for them.
    assert "heartbeat late or missing" in raised_as["A5"]
    assert raised_as["C6"] == {"connector stuck"}
