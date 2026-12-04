"""Which runbook the script applies to which symptom family. A family that is not here
has no rule yet: its incidents are handed over."""

from collections.abc import Mapping

from ocpp_ops.agent.incidents import Symptom
from ocpp_ops.level1.rb01 import heartbeat_late
from ocpp_ops.level1.rb02 import connector_faulted
from ocpp_ops.level1.rb03 import connector_stuck
from ocpp_ops.level1.script import Runbook

RUNBOOKS: Mapping[Symptom, Runbook] = {
    Symptom.HEARTBEAT: heartbeat_late,
    Symptom.FAULTED: connector_faulted,
    Symptom.STUCK: connector_stuck,
}
