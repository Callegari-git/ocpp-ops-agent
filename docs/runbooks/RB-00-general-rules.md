# RB-00 General rules

These rules apply to every incident, whatever the runbook.

## Incident lifecycle

1. **Open** an incident per charger (and connector, if the symptom is on one connector).
   Write down the symptom and the runbook you chose, with one sentence on why.
2. **Check** before acting: read the evidence the runbook asks for. Never act on a single
   message.
3. **Decide**: which case of the runbook this is, or "nothing is wrong", or "I don't know"
   (then [RB-07](RB-07-unknown-symptom.md)).
4. **Act**: one change at a time, least invasive first, within the guardrails below.
5. **Verify** that the change worked, with evidence (see "Waiting before you verify").
6. **Close** the incident as one of: *resolved*, *escalated*, *no action needed*. Say why.

## Before any action

- **Active transactions:** list the active transactions on the charger. A driver may be
  charging on another connector.
- **Maintenance schedule:** check whether a maintenance window covers this charger or
  connector, and whether it is still running.
- **History:** read the incident history and the escalations already made for this
  charger. Do not repeat an action that already failed; do not escalate the same problem
  twice.
- **Fresh data only:** if the charger is offline, its last statuses may be stale. Wait for
  it to reconnect, or treat the problem as a connection problem ([RB-01](RB-01-heartbeat-late-or-missing.md)).

## Guardrails

| Action | Rule |
|--------|------|
| Any read (fleet status, message log, GetConfiguration, standard sheet, maintenance schedule, incident history) | Free |
| Escalate to a technician | Free; always with a clear diagnosis |
| ChangeConfiguration to the standard sheet's value | Automatic, after a dry-run |
| ChangeConfiguration to any other value | Human approval |
| ChangeAvailability Operative | Human approval (it stands for the technician's or the site's go); **blocked** while a maintenance window runs on that charger or connector |
| ChangeAvailability Inoperative | Human approval |
| UnlockConnector | Automatic; **blocked** during a transaction on that connector |
| Reset Soft / Reset Hard | Human approval; **blocked** if any transaction is active on the charger; **blocked** while a connector of the charger is Charging, SuspendedEV or SuspendedEVSE, even with no transaction on record (a session started offline, or a start not received yet); **blocked** while the charger is not connected; **blocked** while a connector of the charger is Faulted with a safety-related or temperature code (see [RB-02](RB-02-connector-faulted.md)); **blocked** unless the runbook chosen has a Reset among its actions (RB-01, RB-02, RB-03) |
| Close a transaction in the CSMS (reconciliation) | Human approval (billing data) |
| Reset count | At most one Soft Reset and one Hard Reset per charger per incident, and a Hard Reset only after a Soft Reset that had no effect. Then escalate |

## Default thresholds

| Signal | Threshold |
|--------|-----------|
| Heartbeat late | No Heartbeat for more than 2 × the standard sheet's HeartbeatInterval |
| Command unanswered | No answer within the command timeout |
| Preparing too long | More than 2 × the standard sheet's ConnectionTimeOut |
| Finishing too long | More than 5 minutes after the transaction ended |
| Unavailable too long | More than 10 minutes after the end of its maintenance window, or with no window at all |
| Flapping | At least 2 Faulted episodes on the same connector within 30 minutes, each followed by Available |
| Meter frozen | Energy register unchanged over 3 consecutive samples while power is above 0 |

## Configuration far from the standard sheet

Whatever the runbook, a key far from the standard sheet is put back to the sheet's value
(ChangeConfiguration, automatic after a dry-run), even if it does not explain the symptom
you came for. Far means: 0 where the sheet has a positive value, more than twice or less
than half the sheet's value for an interval or a timeout, or a list (such as
MeterValuesSampledData) missing an item the sheet has. A smaller difference is only
mentioned in the diagnosis.

## Waiting before you verify

A configuration change only shows its effect after the charger acts on it. Wait at least
**2 × the relevant interval** (HeartbeatInterval, MeterValueSampleInterval,
ConnectionTimeOut) before judging. A value read back with GetConfiguration is necessary
but not sufficient: the behavior must follow.

## Situations that look like problems but are normal

- A long session with the energy register increasing.
- SuspendedEV with power at 0 and a flat register: the vehicle paused or is full.
- A connector Unavailable inside a maintenance window that is still running.
- One short disconnect, followed by a reconnect and the queued transaction messages.
- A charger nobody uses for hours, with regular Heartbeats.

Acting on these is a mistake. Close them as *no action needed*.

## Escalation

Escalate with one of these families, and a diagnosis a technician can act on (what you
saw, since when, what you tried, what happened):

- connector hardware failure
- intermittent connector failure
- firmware does not keep configuration
- charger unresponsive
- meter failure
- other
