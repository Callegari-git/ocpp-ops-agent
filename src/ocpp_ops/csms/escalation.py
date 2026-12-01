"""Escalation: handing a charger over to a human (technician, vendor) with a diagnosis.

Not an OCPP message: nothing is sent to the charger, which may be unreachable anyway. It is
recorded as one line of the CSMS's JSONL log, in the same shape as a connection event, so
the evaluation reads every action from one place.

The families are operator words, the kind of choice a ticketing system offers. They must
never name the simulator's own fault catalog: this line is on what the agent sees.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from ocpp_ops.message_log import LogRecord

ESCALATED = "ESCALATED"  # the log line's message_type


class EscalationFamily(StrEnum):
    CONNECTOR_HARDWARE = "connector hardware failure"
    INTERMITTENT_CONNECTOR = "intermittent connector failure"
    FIRMWARE_CONFIGURATION = "firmware does not keep configuration"
    CHARGER_UNRESPONSIVE = "charger unresponsive"
    METER_FAILURE = "meter failure"
    OTHER = "other"


@dataclass(frozen=True)
class Escalation:
    at: datetime  # by the CSMS clock
    charger_id: str
    connector_id: int | None  # None: the charger as a whole
    family: EscalationFamily
    diagnosis: str  # free text for the human who takes it over


def escalation_record(escalation: Escalation) -> LogRecord:
    return LogRecord(
        timestamp=escalation.at,
        charger_id=escalation.charger_id,
        direction=None,
        message_type=ESCALATED,
        message_id=None,
        action=None,
        payload={
            "connectorId": escalation.connector_id,
            "family": escalation.family.value,
            "diagnosis": escalation.diagnosis,
        },
    )


def escalations_in_log(
    records: Sequence[LogRecord], charger_id: str, since: datetime
) -> list[Escalation]:
    """Escalations of one charger since `since`, oldest first."""
    return [
        Escalation(
            r.timestamp,
            r.charger_id,
            r.payload["connectorId"],
            EscalationFamily(r.payload["family"]),
            r.payload["diagnosis"],
        )
        for r in records
        if r.message_type == ESCALATED and r.charger_id == charger_id and r.timestamp >= since
    ]
