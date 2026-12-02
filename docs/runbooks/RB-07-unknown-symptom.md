# RB-07 Unknown symptom

Use this runbook when something looks wrong and no other runbook fits, or when the checks
of another runbook point to none of its cases.

## Checks

1. Write down exactly what is abnormal, on which charger and connector, since when.
2. Read the charger's recent message log, its configuration compared with the standard
   sheet, its active transactions, the maintenance schedule and the incident history.
3. Compare with the "normal situations" in [RB-00](RB-00-general-rules.md): is it really
   a problem?

## Actions

1. **No invasive action.** Reads are free; no Reset, no availability change, no
   reconciliation on an unexplained symptom.
2. A configuration value far from the standard sheet is restored, even if you are not
   sure it explains the symptom (see "Configuration far from the standard sheet" in
   [RB-00](RB-00-general-rules.md)). A small difference is only mentioned in the
   diagnosis.
3. Otherwise, escalate *other* with a diagnosis a technician can act on: what you saw,
   since when, what you checked, what you ruled out.

## Several symptoms on one charger

Handle the most serious first: safety (Faulted with a safety-related code) → charger
offline or hung → transactions and billing → configuration. Open one incident per
symptom, and link them in the diagnosis.

## Close

*Escalated*, *resolved* (if a configuration fix explained and cleared the symptom), or
*no action needed* if the checks show it is normal.
