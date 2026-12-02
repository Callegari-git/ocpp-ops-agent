# RB-06 Meter values missing or wrong

## Triggers

- A connector Charging with an active transaction and no MeterValues for more than
  2 × the standard sheet's MeterValueSampleInterval.
- MeterValues without the energy register (Energy.Active.Import.Register).
- An energy register that does not increase.

## Checks

1. **Configuration:** MeterValueSampleInterval and MeterValuesSampledData, compared with the
   standard sheet.
2. **The last samples** of the transaction: energy register, power (Power.Active.Import),
   timestamps.
3. **The connector's status:** Charging, SuspendedEV, SuspendedEVSE.

## Tell the cases apart

| What you see | What it means |
|--------------|---------------|
| No MeterValues at all, MeterValueSampleInterval 0 or far from the sheet | Sampling switched off by configuration |
| MeterValues arrive, but without the energy register; MeterValuesSampledData does not list it | Wrong sampled data configuration: billing has no energy |
| SuspendedEV, power 0, register flat | The vehicle paused or is full. Normal: close as *no action needed* |
| Charging, power above 0, register unchanged over 3 consecutive samples | The meter is frozen: energy is not counted |

## Actions

**Sampling switched off / wrong sampled data**
1. ChangeConfiguration of the key to the standard sheet's value. A Reset does not fix this:
   the configuration is kept across reboots.

**Meter frozen**
1. Escalate *meter failure*: which connector, since when, power seen, frozen register value.
   Billing is at risk.
2. Let the driver finish: no Reset, no remote stop during the active transaction.
3. Ask for human approval for ChangeAvailability Inoperative on that connector, so that no
   other session runs uncounted until the technician comes. During the session the charger
   answers Scheduled and takes the connector out of service when the session ends.

## Verify

- Configuration: GetConfiguration shows the sheet's value, and the next MeterValues of
  every active transaction arrive at the interval with the energy register (wait
  2 × MeterValueSampleInterval). With no session running, the configuration check is all
  you can do: say so.

- Frozen meter: the escalation is recorded, and the connector reports Unavailable once
  the session has ended.

## Close

*Resolved* when samples arrive with the energy register; *escalated* for a frozen meter;
*no action needed* for a suspended vehicle.
