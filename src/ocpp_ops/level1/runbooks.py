"""Which runbook the script applies to which symptom family. A family that is not here
has no rule: its incidents are handed over. That is RB-07, "unknown symptom", for a script:
it never acts on what it cannot name."""

from collections.abc import Mapping

from ocpp_ops.agent.incidents import Symptom
from ocpp_ops.level1.rb01 import heartbeat_late
from ocpp_ops.level1.rb02 import connector_faulted
from ocpp_ops.level1.rb03 import connector_stuck
from ocpp_ops.level1.rb04 import connector_unavailable
from ocpp_ops.level1.rb05 import transaction_anomaly
from ocpp_ops.level1.rb06 import meter_values
from ocpp_ops.level1.script import Runbook

RUNBOOKS: Mapping[Symptom, Runbook] = {
    Symptom.HEARTBEAT: heartbeat_late,
    Symptom.FAULTED: connector_faulted,
    Symptom.STUCK: connector_stuck,
    Symptom.UNAVAILABLE: connector_unavailable,
    Symptom.TRANSACTION: transaction_anomaly,
    Symptom.METER: meter_values,
}
