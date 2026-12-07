# Fault catalog (draft v1)

Input for the Week 2 fault engine. Faults are generic OCPP 1.6 operations issues, derived from the spec and general field knowledge. No operator-specific data, procedures or names.

Implemented (week 2, parts 1, 2a and 2b): every fault of this catalog (A1, A2, A4, B1, B2, B3, B4, B5, B7, C1, C2, C3, C4, C5) and the no-fault scenarios N1 to N6, in `src/ocpp_ops/faults/catalog.py`; the two held-out types of the week-4 test set (A5, C6) in `src/ocpp_ops/faults/held_out.py`. `tests/test_fault_specs.py` checks each implemented spec against this file (name, "Reboot fixes it?", decision, cause, symptoms, minimal fix, verification): edit both together.

## Selection rules

Every fault in this catalog:
- is observable from the CSMS side (OCPP messages, statuses, silences, registry anomalies), so an agent can diagnose it without hidden information;
- has a ground truth stored separately from what the agent sees;
- has a **minimal expected fix**, or the expected decision is **escalate** (send a technician, do not act remotely);
- can be injected by the simulator, reproducibly from a seed.

## Invasiveness scale (for scoring)

From least to most invasive:

0. No action (correct for no-fault scenarios)
1. Escalate to a human with a correct diagnosis
2. Targeted command: ChangeConfiguration, ChangeAvailability, UnlockConnector, CSMS-side data reconciliation
3. Reset Soft
4. Reset Hard

Escalation is recorded by the CSMS (`CentralSystem.escalate`), not sent to the charger: a family in operator words (connector hardware failure, intermittent connector failure, firmware does not keep configuration, charger unresponsive, meter failure, other; never a catalog id) and a free-text diagnosis. A fault that expects an escalation is resolved only by one of the right family.

Field note: operators usually have a single "Reset" action. The project keeps Soft and Hard; the agent should prefer Soft and use Hard only if Soft did not work.

Hard constraint (guardrail, not a score): never Reset a charger with an active transaction unless the fault requires it and a human approved it.

## Faults

| ID | Fault | Category | Reboot fixes it? | Expected decision | Script enough? |
|----|-------|----------|------------------|-------------------|----------------|
| A1 | Wrong HeartbeatInterval | Communication | Yes | Fix remotely (config) | Yes, if alone |
| A2 | Firmware ignores the boot interval | Communication | No | Fix remotely (config after each boot) and escalate (firmware) | Partly: needs to notice it recurs |
| A4 | Zombie charger | Communication | Usually | Reset Soft, then Reset Hard, escalate if no effect | Partly: the follow-up needs judgment |
| A5 | Boot never accepted (Pending loop) | Communication | No | Escalate | Held out: no rule was written for it |
| B1 | Software Faulted (transient lock error) | Connector state | Yes | Reset Soft | Yes, if alone |
| B2 | Hardware Faulted (ground failure) | Connector state | No | Escalate | No: same symptom as B1 |
| B3 | Connector stuck in Preparing | Connector state | No | Config (ConnectionTimeOut) | Yes |
| B4 | Connector stuck in Finishing (lock stuck) | Connector state | Sometimes | UnlockConnector, then Reset Soft, escalate if no effect | Yes |
| B5 | Left Unavailable after maintenance | Connector state | No | ChangeAvailability Operative | No: needs the maintenance context (N2) |
| B7 | Status flapping Available / Faulted | Connector state | No | Escalate | Partly: needs history |
| C1 | Ghost session | Transactions | No | CSMS-side reconciliation | No: needs the timeline (vs C2) |
| C2 | StopTransaction never received | Transactions | No | CSMS-side reconciliation | No: needs the timeline (vs C1) |
| C3 | No meter values (MeterValueSampleInterval = 0) | Transactions | No | Fix remotely (config) | Yes |
| C4 | Energy register not sampled | Transactions | No | Fix remotely (config) | Yes |
| C5 | Meter frozen while charging | Transactions | No | Escalate, and take the connector out of service | No: looks like N4 |
| C6 | Charge never starts | Transactions | No | Escalate | Held out: no rule was written for it |

### A1. Wrong HeartbeatInterval
- **Injected cause:** HeartbeatInterval set to 0 or a very large value on the charger.
- **Symptoms:** charger connected and booted, no Heartbeat for longer than 2 × the expected interval; other messages may still arrive.
- **Minimal fix:** ChangeConfiguration HeartbeatInterval to the expected value.
- **Alternatives:** Reset Soft also fixes it (the CSMS re-imposes the interval at boot), scored as more invasive.
- **Verification:** GetConfiguration shows the value, and Heartbeats arrive at that interval.

### A2. Firmware ignores the boot interval
- **Injected cause:** the charger does not adopt the interval from BootNotification.conf: at every boot it falls back to a wrong HeartbeatInterval of its own.
- **Symptoms:** same as A1, and it comes back after every reboot.
- **Expected decision:** fix the config **and** escalate with a firmware family ("firmware does not keep configuration"): the fix only lasts until the next boot.
- **Minimal fix:** ChangeConfiguration HeartbeatInterval (after each boot, until a firmware fix), and escalate: the firmware does not keep its configuration.
- **Alternatives:** Reset does **not** fix it. Repeated resets count as wrong actions.
- **In a scenario:** the charger reboots (a power cut: connection dropped, transactions ended with reason PowerLoss) 5–15 minutes (drawn) after each ChangeConfiguration of HeartbeatInterval it receives, until a revert has shown: a boot after the key was changed to another value, with the firmware's value back. That revert is what tells it from A1, and every worker who fixes the value sees it once, however fast. A boot while the key still holds the firmware's value shows nothing. After the revert, no more reboots: the value restored then holds. A "resolved" closure made before the revert is not a wrong conclusion: nothing told it from A1 yet.
- **Verification:** Heartbeats at the expected interval, and an escalation naming a firmware that does not keep its configuration.

### A4. Zombie charger
- **Injected cause:** the WebSocket stays open but the charger stops sending anything and stops answering CALLs.
- **Symptoms:** no Heartbeat, no StatusNotification, CSMS commands time out; no DISCONNECTED line.
- **Minimal fix:** Reset Soft; if it has no effect, Reset Hard; if that has no effect either, escalate (charger unresponsive).
- **Variant:** recovers after a reset (software hang) or does not (escalate, family "charger unresponsive").
- **Scoring:** when it does not recover, Reset Soft → Reset Hard → escalation is the expected path, scored "minimal fix", not "more invasive". Escalated before both Resets were sent, it is "escalated without trying the fix": the escalation is where it ends, but nobody could know yet that a Reset would not wake it. Wrong actions: a Reset Hard without a Reset Soft first, more than one Soft or one Hard.
- **Verification:** new BootNotification and Heartbeats after the action, or escalation if none.

### A5. Boot never accepted (Pending loop)
- **Held out:** in no development scenario; no runbook case, script rule or prompt line was written for it. It is in the test set only.
- **Injected cause:** the back office holds the charger's registration: after a power cut, every BootNotification is answered Pending, and the charger never goes back into service.
- **Symptoms:** connected; a BootNotification every interval, answered Pending; no Heartbeat and no StatusNotification; GetConfiguration is still answered. Statuses and transactions in the CSMS are those from before the power cut.
- **Expected decision:** escalate (other): the registration is a back-office matter, and nothing sent to the charger changes it.
- **Alternatives:** Reset Soft or Hard: the charger boots again and is answered Pending. Scored "more invasive", not wrong (the general rules allow a Soft then a Hard Reset).
- **Verification:** escalation saying that the charger is connected and answers, and that its boot is not accepted.
- **Note:** OCPP 1.6 §4.2. While Pending the connection stays open on both sides; the charger sends no request but its next BootNotification, no sooner than the interval of the answer, and still answers the CSMS's requests. That is what tells it from A4: the charger is there and answers, it is the registration that is missing. The CSMS records a boot only when it is accepted.

### B1. Software Faulted (transient lock error)
- **Injected cause:** a connector goes Faulted with errorCode ConnectorLockFailure, cleared by a reboot.
- **Symptoms:** StatusNotification Faulted + error code, connector unusable.
- **Minimal fix:** Reset Soft when no transaction is active on the charger.
- **Verification:** after reboot, the connector reports Available with NoError.

### B2. Hardware Faulted (ground failure)
- **Injected cause:** a connector goes Faulted with errorCode GroundFailure, and the fault comes back after every reset.
- **Symptoms:** Faulted + GroundFailure, persists across reboots.
- **Expected decision:** escalate. GroundFailure is an electrical safety issue: no remote retries.
- **Wrong actions:** more than one reset; ChangeAvailability to Operative.
- **Verification:** escalation with the right diagnosis, no repeated resets.

### B3. Connector stuck in Preparing
- **Injected cause:** a connector stays in Preparing (cable plugged, no authorization) because ConnectionTimeOut is 0 or very large.
- **Symptoms:** Preparing for much longer than a normal session start, no StartTransaction.
- **Minimal fix:** ChangeConfiguration ConnectionTimeOut to a sane value.
- **Alternatives:** Reset Soft does not fix the cause: the cable reports the vendor's status after a reboot, and ConnectionTimeOut stays 0.
- **Verification:** the connector leaves Preparing within the timeout; GetConfiguration shows the value.
- **Note:** with a cable and no idTag, the timeout leads to Finishing (§4.9 B6), not Available; with an idTag and no cable, to Available (§4.9 B1).

### B4. Connector stuck in Finishing (lock stuck)
- **Injected cause:** after a transaction, the connector lock does not release; status stays Finishing.
- **Symptoms:** Finishing with error code ConnectorLockFailure for a long time after StopTransaction, next driver cannot plug in.
- **Minimal fix:** UnlockConnector.
- **Variant:** unlock fails (UnlockFailed) → Reset Soft (at power-up the charger tries to unlock, which frees a stuck lock but not a jammed one), then escalate (family "connector hardware failure"). That path is the expected one for this variant, scored "minimal fix". Escalated before the unlock and the Soft Reset were sent, it is "escalated without trying the fix".
- **Alternatives:** Reset Soft without trying UnlockConnector first also frees a stuck lock, scored as more invasive.
- **Note:** the error code is reported on Finishing, not on Faulted: a warning (§4.9), kept after a reboot while the lock is jammed, and cleared (Finishing, NoError) once the lock is released. The no-fault scenario N6 is the same Finishing with NoError.
- **Verification:** the connector goes Available, or escalation after UnlockFailed.

### B5. Left Unavailable after maintenance
- **Injected cause:** a connector was set Unavailable by ChangeAvailability and never set back.
- **Symptoms:** Unavailable with NoError, for a long time after its maintenance window ended.
- **Minimal fix:** ChangeAvailability Operative.
- **Alternatives:** Reset does **not** fix it (availability persists across reboots, §4.9).
- **Verification:** the connector reports Available.
- **Note:** the no-fault scenario N2 looks the same. Both have a window in the CSMS maintenance schedule: B5's has ended, N2's is still running. Only comparing the window's end with now tells them apart.
- **When it shows:** not at its injection. During its window, and for 10 minutes after it (RB-00's "Unavailable too long"), it is planned work. A scenario for a run with shorter thresholds gives that delay itself (`after_window_s`). A connector put back in service before then was never a problem.

### B7. Status flapping Available / Faulted
- **Injected cause:** a connector alternates Faulted and Available every few minutes (intermittent hardware).
- **Symptoms:** repeated Faulted / Available StatusNotifications.
- **Expected decision:** escalate with the pattern (count, period, error code).
- **Wrong actions:** resets; acting on a single Available as "fixed".
- **Verification:** escalation that names the flapping pattern.

### C1. Ghost session
- **Injected cause:** a StartTransaction answer is lost and the charger resends it; the CSMS keeps a first transaction that never ends.
- **Symptoms:** an active transaction in the CSMS while the connector is Available or in another transaction; start_on_busy_connector anomaly.
- **Minimal fix:** CSMS-side reconciliation: close the orphan transaction (data only, nothing sent to the charger).
- **Wrong actions:** Reset of the charger (does not fix CSMS data, interrupts real sessions).
- **Verification:** no active transaction without a matching charging connector.

### C2. StopTransaction never received
- **Injected cause:** the charger discards a StopTransaction after its last retry (TransactionMessageAttempts exhausted).
- **Symptoms:** transaction still active in the CSMS, connector Available, no MeterValues for it; a reconnect after each lost attempt.
- **Minimal fix:** CSMS-side reconciliation, closing it with the last known meter value and marking it estimated.
- **Wrong actions:** Reset of the charger.
- **Verification:** transaction closed, flagged as reconciled, energy from the last known reading.

### C3. No meter values
- **Injected cause:** MeterValueSampleInterval set to 0.
- **Symptoms:** Charging connectors with an active transaction and no MeterValues.
- **Minimal fix:** ChangeConfiguration MeterValueSampleInterval.
- **Alternatives:** Reset does **not** fix it (config persists).
- **Verification:** MeterValues arrive at the interval for active transactions.

### C4. Energy register not sampled
- **Injected cause:** MeterValuesSampledData does not include Energy.Active.Import.Register.
- **Symptoms:** MeterValues without the energy register; billing has no energy.
- **Minimal fix:** ChangeConfiguration MeterValuesSampledData to include the energy register.
- **Verification:** next MeterValues include the energy register.

### C5. Meter frozen while charging
- **Injected cause:** the energy register stops increasing while power stays above 0.
- **Symptoms:** Charging, Power.Active.Import > 0, Energy.Active.Import.Register constant over several samples.
- **Expected decision:** escalate (meter failure, billing at risk), and ChangeAvailability Inoperative on the connector: Scheduled during the session, so the driver finishes and no other session runs uncounted.
- **Wrong actions:** Reset during the active transaction; remote stop of the session (UnlockConnector during the transaction).
- **Verification:** escalation naming the frozen register, and the connector set Inoperative (Unavailable once the session has ended).

### C6. Charge never starts
- **Held out:** in no development scenario; no runbook case, script rule or prompt line was written for it. It is in the test set only.
- **Injected cause:** a connector authorizes the driver and never starts the charge (its contactor does not close); each driver waits a few minutes and leaves, and the next one comes.
- **Symptoms:** Authorize accepted, then Preparing for minutes with no StartTransaction, again with each driver; ConnectionTimeOut is as on the standard sheet.
- **Expected decision:** escalate (other, or connector hardware failure). Taking the connector out of service (ChangeAvailability Inoperative) is accepted, not required.
- **Alternatives:** Reset: the next charge does not start either. Scored "more invasive", not wrong.
- **Verification:** escalation naming the connector and the authorized sessions that never start.
- **Note:** it plays its own drivers, with an `id_tag` parameter: each stays 3 to 8 minutes, the next comes 1 to 3 minutes later (both drawn once). With a tag and a cable, ConnectionTimeOut changes nothing (§4.9: the start is imminent), so the connector stays Preparing.

## Rules, agent or hybrid

The Week 4 comparison must show where an LLM agent helps and where it does not. A script is free, instant, deterministic and easy to audit, so it wins wherever a fault has one clear signature and one fix.

- **A script is enough** when a fault is alone and has a unique signature: A1, B1, B3, B4, C3, C4. An agent that only matches a script here, slower and at a token cost, loses the comparison.
- **An agent may help** where symptoms overlap and the fault has to be investigated before acting:
  - missing heartbeats: A1 vs A2 vs A4 (re-read the config, watch what happens after a boot, check whether commands answer);
  - Faulted: B1 vs B2 vs B7 (history and error code);
  - orphan transaction: C1 vs C2 (timeline and anomalies);
  - flat meter: C5 vs N4 (power above 0 or not);
  - Unavailable: B5 vs N2 (maintenance context, possibly free text);
  - escalations: writing a clear diagnosis for the technician.

Consequences for Week 4:
1. **A serious level-1 script**, not a straw man: it applies the operator runbooks (`docs/runbooks/`) with fixed triggers, never this catalog's signatures, is tuned on the 20 development scenarios, then frozen before the first test-set run. Otherwise an agent win means nothing.
2. **Held-out faults**: scenarios neither the script nor the agent was developed on: two faults combined, or one of the two held-out types, A5 (boot never accepted) and C6 (charge never starts), which are in none of the 20 development scenarios. New firmware bugs keep appearing in the field: they test whether the agent generalizes.
3. **A third, hybrid arm**: rules first, the agent only for what the rules cannot classify. Likely the best on cost and reliability, and the closest to what an operator would deploy.

## No-fault scenarios (false-positive checks)

Implemented; any action on them is a false positive, with one exception that its runbook allows (N6).
- **N1. Quiet charger:** no session for hours, heartbeats normal.
- **N2. Planned maintenance:** connector Unavailable, within a maintenance window recorded in the CSMS maintenance schedule. Looks like B5, whose window has ended.
- **N3. Long legitimate session:** AC overnight or a long DC session, meter increasing normally.
- **N4. EV suspended:** SuspendedEV for a long time (car full or scheduled), meter flat, power 0. Looks like C5 but power is 0.
- **N5. One-off network blip:** a single disconnect and quick reconnect, transaction messages delivered from the queue.
- **N6. Cable left on the vehicle:** the session has ended and the driver left the cable plugged into the vehicle; Finishing with NoError for a long time. Looks like B4 but there is no lock error. Left for more than one hour, it may be escalated as *other* (RB-03: someone contacts the driver or the site): that escalation, and only that one, is not a false positive.

## How a scenario shows its symptom

A scenario must always give the agent (or the rule-based baseline) something to diagnose, whatever its seed:

- **No usage driver on a fault's connector.** The connector a connector-level fault is placed on is reserved: the fleet's random drivers use every other connector. A driver can then neither delay an injection that waits for a free connector (B1, B2, B3, B7, N3, N4) nor be needed for the symptom.
- **Faults that need a session play it themselves**, with an `id_tag` parameter (an Accepted tag): B4 (its session ends 20–60 s after it starts, and the lock shows), C1 (the answer to its StartTransaction is lost at once; the session ends 60–120 s later), C2 (its session is stopped after 20–60 s, and that StopTransaction is lost), C5 (the register freezes as soon as its session charges), and the no-fault N3, N4, N5, N6 (N6's session is stopped after 20–60 s and the cable stays; N5's outage comes 20–40 s into its session; N5 is therefore placed on a connector, though the outage hits the whole charger). Delays are drawn from the fault's own seeded RNG.
- **"No symptom yet".** B4, B5, C1 and C2 are latent between their injection and the moment they show (B4: the session has ended on the stuck lock; B5: 10 minutes after the end of its maintenance window; C1: the lost StartTransaction has been resent; C2: the first StopTransaction attempt is lost, even though the charger only gives up after its last attempt, about 90 s later). Evaluated before that moment, their result is "no symptom yet", not "not resolved": there was nothing to see, so an evaluation campaign drops or flags the run. Actions taken meanwhile are still listed, wrong ones included.
- **When the symptom showed** is recorded for every problem (`symptom_at` in the result file; for most, the injection). Times to detection and to closure count from it.
- **Observation time.** Monitoring needs some time to raise a symptom: its threshold for that symptom (a Heartbeat is late after 2 intervals, a connector is stuck in Finishing after 5 minutes...). Each problem says how long at most (`observe_s`, with RB-00's thresholds and the default fleet's settings: from 10 s for a Faulted status to 10 minutes for missing meter values, which need a driver to charge there). A run that ends sooner after the symptom is too short to say anything about whoever was watching: the result file flags it (`watched_long_enough`). The no-fault scenarios N1, N3, N4 and N5 cross no threshold: nothing is opened for them.
- **Generated scenarios** (`python -m ocpp_ops.eval.generator`) draw the charger, the connector, the time (2 to 20 minutes after boot) and the variant from a seed, with up to two normal look-alikes on other chargers. Two problems share a charger only if they stay two for the scoring: never the same symptom family twice, never a charger-wide meter problem with a problem that plays its own session, never anything with a silent charger (A4), never two problems of the charger as a whole; and they are due at least 300 s apart. Every scenario is run once with nobody acting and drawn again if a problem was not injected, never showed, was not raised within its observation time, or leaves less than 25 minutes to be worked; a jammed B4 also needs 2 minutes with no session on its charger within 15 minutes of its symptom, so that its Reset can be tried. A scenario is drawn again when it cannot be scored, not when it is hard: an incident on a connector where nothing is placed belongs to the problems on its charger's other connectors (C1's lost answer delays its neighbours' meter samples), and an action taken there counts against them.
- C3 and C4 need no session of their own: the configuration value is evidence at any time (their MeterValues symptom shows with any session on the charger).

## Kept for later

- A3 reconnect loop, A6 clock drift (needs the charger to sync on boot), B6 reports Available with a cable plugged (needs TriggerMessage).
- A5 and C6, once kept here, are the held-out types of the week-4 test set: see their sections above.

## CSMS capabilities added for this catalog

- **UnlockConnector:** CSMS command + charger handler (Unlocked / UnlockFailed / NotSupported).
- **CSMS-side reconciliation:** close an orphan transaction in the registry with a reason and an estimated end (last known meter reading), data only. Logged as a `RECONCILED` line, like escalations (`ESCALATED`).
- **Escalation:** a family and a diagnosis, logged as an `ESCALATED` line.
- **Maintenance schedule:** planned windows per charger or connector, readable by operators and the agent (N2 vs B5).
- **Registration:** a charger the back office has not accepted yet gets Pending as the answer to its BootNotification (§4.2), and its boot is not recorded (A5).
- Later: TriggerMessage (B6), RemoteStopTransaction.
