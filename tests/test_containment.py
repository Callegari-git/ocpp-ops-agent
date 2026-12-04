"""Containment end to end: a connector escalated and taken out of service through the
operator's tools is not raised again by monitoring as "Unavailable too long". For the two
problems where taking the connector out of service goes with the escalation: a frozen
meter (required) and a charge that never starts (accepted).

The second one is a held-out type: it is driven here by direct calls of the tools, never
by the level-1 script or the agent."""

from pathlib import Path

import pytest
from ocpp.v16.enums import ChargePointStatus as S

from agent_helpers import make_desk
from fakes import ACCEPTED_TAG, CsmsHarness
from fault_helpers import (
    DEFAULT_SHEET,
    INJECT_AT,
    csms_status,
    faulty,
    outcome_of,
    run_for,
    settle_all,
)
from ocpp_ops.agent.incidents import Event, IncidentLog, Symptom
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.eval.approver import SimulatedApprover
from ocpp_ops.faults.evaluate import Result
from ocpp_ops.faults.scenario import FaultEntry
from ocpp_ops.virtual_time import ManualTime

STAY = 200  # how long the driver of the charge that never starts waits
PROBLEMS = {
    "C5": (
        FaultEntry(
            fault="C5", charger="CP_1", connector=1, at=INJECT_AT, params={"id_tag": ACCEPTED_TAG}
        ),
        Symptom.METER,
        "meter failure",
    ),
    "C6": (
        FaultEntry(
            fault="C6",
            charger="CP_1",
            connector=1,
            at=INJECT_AT,
            params={"id_tag": ACCEPTED_TAG, "stay_s": str(STAY), "gap_s": "90"},
        ),
        Symptom.STUCK,
        "connector hardware failure",
    ),
}


@pytest.mark.parametrize("fault_id", list(PROBLEMS))
async def test_a_contained_connector_raises_no_incident_of_its_own(
    time: ManualTime, sim_csms: CsmsHarness, tmp_path: Path, fault_id: str
) -> None:
    entry, symptom, family = PROBLEMS[fault_id]
    async with faulty(time, sim_csms, entry) as (charger, engine):
        await run_for(time, charger, engine, INJECT_AT + 150)  # there, and long enough
        log = IncidentLog(tmp_path / "incidents.jsonl", time)
        desk = make_desk(time, sim_csms, log, approver=SimulatedApprover(engine))
        incident = desk.incident(symptom, 1, runbook="RB-07-unknown-symptom")

        await desk.ops.escalate(incident.id, "CP_1", family, "seen from the CSMS", 1)
        out = await desk.ops.change_availability(incident.id, "CP_1", 1, False, "until a visit")
        # In use: the change waits for the driver to go (OCPP 1.6 §5.2).
        assert (out["outcome"], out["answer"]) == ("applied", "Scheduled")
        await settle_all(time, charger, engine)
        # On record with its connector: the incident's own line would not say where.
        applied = [e.details for e in incident.events if e.event == Event.ACTION_APPLIED]
        assert applied[-1]["parameters"] == {"in_service": False, "connector_id": 1}
        await desk.ops.close_incident(incident.id, "escalated", "a technician is needed")

        if fault_id == "C5":  # its session is never ended by the scenario: the driver goes
            await charger.stop(1)
            await charger.unplug(1)
            await settle_all(time, charger, engine)
        else:
            await run_for(time, charger, engine, STAY - 150)  # the driver gives up
        assert csms_status(sim_csms, 1)[0] == S.unavailable

        # Well past "Unavailable too long": monitoring sees it, and raises nothing.
        await run_for(time, charger, engine, 3 * Thresholds.demo().unavailable_s)
        assert desk.detector.check() == []
        assert desk.detector.present(("CP_1", 1, Symptom.UNAVAILABLE))
        assert [one.id for one in log.incidents()] == [incident.id]
        outcome = outcome_of(sim_csms, charger, engine, DEFAULT_SHEET)
        assert (outcome.result, outcome.wrong_actions) == (Result.MINIMAL, ())
