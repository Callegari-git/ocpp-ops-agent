"""Reconciliation: closing, in the CSMS's own records, a transaction the charger will never
close (its StopTransaction was lost, or it is a duplicate of one the charger restarted).

Data only: nothing is sent to the charger. Recorded as one line of the JSONL log, like an
escalation, so the evaluation counts it with the other actions.
"""

from ocpp_ops.csms.registry import FinishedTransaction
from ocpp_ops.message_log import LogRecord

RECONCILED = "RECONCILED"  # the log line's message_type


def reconciliation_record(charger_id: str, transaction: FinishedTransaction) -> LogRecord:
    return LogRecord(
        timestamp=transaction.reconciled_at,
        charger_id=charger_id,
        direction=None,
        message_type=RECONCILED,
        message_id=None,
        action=None,
        payload={
            "transactionId": transaction.id,
            "reason": transaction.reconciled,
            "meterStop": transaction.meter_stop,
            "estimated": transaction.estimated,
        },
    )
