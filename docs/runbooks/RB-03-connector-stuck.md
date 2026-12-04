# RB-03 Connector stuck in Preparing or Finishing

## Triggers

- Preparing for more than 2 × the standard sheet's ConnectionTimeOut, with no
  StartTransaction.
- Finishing for more than 5 minutes with no active transaction: after a session ended
  (StopTransaction received), or with a cable plugged in and never authorized.

A connector in Charging for a long time is **not** this runbook: a long session with the
energy register increasing is normal.

## Checks

1. **Status and since when** (status duration), the error code on the last
   StatusNotification, and the last transaction on this connector: did it end? when?
2. **Configuration:** ConnectionTimeOut compared with the standard sheet.
3. **Active transactions** on the connector and on the charger.
4. **Incident history:** was this connector already unlocked or escalated?

## Tell the cases apart

| What you see | What it means |
|--------------|---------------|
| Preparing far too long, ConnectionTimeOut 0 or much larger than the sheet | The charger never gives up waiting for an authorization: wrong timeout configuration |
| Preparing far too long, ConnectionTimeOut as on the sheet | Unusual: treat as [RB-07](RB-07-unknown-symptom.md) |
| Finishing for long with no active transaction, error code ConnectorLockFailure | The lock did not release: the driver cannot take the cable out |
| Finishing for long with no active transaction, NoError | The driver left the cable plugged into the vehicle, after a session or without ever starting one. The cable is still on a vehicle: do not unlock it remotely |

## Actions

**Wrong timeout configuration**
1. ChangeConfiguration ConnectionTimeOut to the standard sheet's value.
   A Reset does not fix this: the timeout stays wrong after the reboot.

**Lock did not release**
1. Check there is no transaction on this connector.
2. UnlockConnector on this connector.
3. If the answer is UnlockFailed: Reset Soft (human approval; blocked if a transaction is
   active on the charger). At power-up the charger tries to release its locks, which can
   free a lock that is only stuck.
   If the Reset is blocked by a session on another connector, wait for that session to
   end and try again. Do not escalate on the block alone: the Reset has not been tried.
4. If the connector is still in Finishing after the reboot, escalate *connector hardware
   failure* (lock jammed), saying that the unlock and the reset were tried.
   If the unlock answer was NotSupported, escalate *other*.

**Cable left on the vehicle**
1. No remote action: unlocking would free a cable that is still attached to a vehicle.
2. Close as *no action needed*. If it lasts more than one hour, escalate *other* so that
   someone can contact the driver or the site.

## Verify

- Timeout fixed: GetConfiguration shows the sheet's value, and the connector leaves
  Preparing within the timeout (wait up to 2 × ConnectionTimeOut).
- Unlock: answer Unlocked (or, after a reset, the lock released), then the connector goes
  Available within a few minutes.

## Close

*Resolved* when the connector leaves the stuck status; *escalated* after UnlockFailed and
a reset without effect; *no action needed* for a cable left on a vehicle.
