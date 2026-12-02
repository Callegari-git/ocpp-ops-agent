# Operator runbooks

Procedures for the operations agent (and for the level-1 script, which applies the same
steps with fixed triggers). They are written **by symptom**, the way an operator meets a
problem, not by cause: one runbook covers several possible causes, and part of the work
is telling them apart before acting.

Written from the OCPP 1.6 specification and general field knowledge only. No operator's
internal procedure is reproduced here.

| Runbook | Use it when you see |
|---------|---------------------|
| [RB-00 General rules](RB-00-general-rules.md) | Always: read it before any other runbook |
| [RB-01 Heartbeat late or missing](RB-01-heartbeat-late-or-missing.md) | No Heartbeat for more than 2 × the expected interval, or a charger that stopped talking |
| [RB-02 Connector Faulted](RB-02-connector-faulted.md) | A connector (or connector 0) reports Faulted with an error code |
| [RB-03 Connector stuck in Preparing or Finishing](RB-03-connector-stuck.md) | A connector stays in Preparing or Finishing far longer than a normal start or end of session |
| [RB-04 Connector Unavailable](RB-04-connector-unavailable.md) | A connector (or the whole charger) reports Unavailable |
| [RB-05 Transaction anomaly](RB-05-transaction-anomaly.md) | An active transaction that does not match what the connector shows, or a transaction anomaly in the CSMS |
| [RB-06 Meter values missing or wrong](RB-06-meter-values.md) | A charging session with no MeterValues, MeterValues without the energy register, or a register that does not move |
| [RB-07 Unknown symptom](RB-07-unknown-symptom.md) | Something looks wrong and no runbook above fits |

Each runbook has the same parts: **Triggers**, **Checks**, **Tell the cases apart**,
**Actions** (least invasive first), **Verify**, **Escalate**, **Close**.
