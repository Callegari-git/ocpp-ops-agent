# RB-05 Transaction anomaly

## Triggers

- An active transaction in the CSMS while its connector is Available, or busy with another
  transaction.
- A transaction anomaly recorded by the CSMS (start on a busy connector, unknown
  transaction id).

## Checks

1. **The transactions on this connector:** active ones and recent finished ones, with their
   start time, idTag, meterStart and last MeterValues.
2. **Timeline in the message log:** StartTransaction / StopTransaction, MeterValues,
   DISCONNECTED / CONNECTED lines, CSMS anomalies, in order.
3. **The connector's status now**, and whether the charger is online.

## Tell the cases apart

| What you see | What it means |
|--------------|---------------|
| Two active transactions on one connector, a "start on a busy connector" anomaly, same idTag and close start times; the older one gets no MeterValues after the newer one started | The charger started the same session twice (an answer was lost and it resent the start). The older transaction is an orphan |
| One active transaction, connector Available (or a new session), no MeterValues for it since, and reconnects after it ended on the charger's side | The charger's StopTransaction never arrived: it gave up after its retries |
| The charger is offline or just reconnected and is still delivering queued messages | Not an anomaly yet: the stop may still arrive. Wait until the charger is online and its queue is delivered |

## Actions

Never Reset the charger for a transaction anomaly: a Reset does not repair CSMS data and
interrupts real sessions.

**Orphan from a repeated start**
1. Close the **older** transaction in the CSMS (reconciliation, human approval), with the
   reason. Leave the live one untouched.

**Stop never received**
1. Make sure the charger is online and has delivered its queued messages.
2. Close the transaction in the CSMS (reconciliation, human approval), with the last known
   meter reading; it is marked as estimated.

## Verify

- No active transaction left without a matching connector in use.
- The closed transaction is marked reconciled, with the energy from the last known reading.

## Close

*Resolved* after reconciliation; *no action needed* if the stop arrived while you waited.
