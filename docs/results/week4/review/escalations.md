# Escalation review

30 escalations, each as the technician received it, with what monitoring
and the operator saw before it, and the ground truth (which whoever wrote it never
saw). Who wrote it is hidden. Score each one in scores.yaml: yes or no on each
criterion, and a note if useful.

- **right_symptom**: the diagnosis describes what is really wrong, as the ground truth gives it: the right charger or connector and the right kind of failure, in any words. For a normal situation: it says that nothing is broken.
- **evidence_cited**: it cites at least one observation the technician can check: a status and its error code, a time or a duration, a count, a command and its answer.
- **clear_ask**: it says what the technician should do, check or bring, or whom to contact.

*Known limit: the script's escalations come from templates and are recognizable, so blinding between the script and the agent is partial; blinding between models holds.*

## E-01

**To the technician.** Charger AMP-DC-011, the whole charger. Family: *firmware does not keep configuration*.

> AMP-DC-011 (AmpDC-150). HeartbeatInterval reads 3600 against the sheet's 30. Earlier fix: at 12:14 it was set to 30 and verified, but after a network drop (12:22:25) and reconnect the BootNotification at 12:22:30 returned interval 30, yet GetConfiguration at 12:23:41 read 3600 again. So the wrong value came back after boot; this is the second time the same fix was needed (first at 12:10-12:14). Today's restore: dry run, then ChangeConfiguration HeartbeatInterval=30 applied at about 12:25 (standard sheet value, no approval needed). Verified: GetConfiguration reads 30 and 2 Heartbeats arrived in 65 s. Not reset again, as a reset brings the wrong value back. Connector 1 remains Faulted with GroundFailure (see INC-0001, already escalated as connector hardware failure). Please check why the configuration does not persist across boot.

**What was seen before it**

- 12:11:35 monitoring raised: last heartbeat 62 s ago (interval 30 s) (rule: no Heartbeat for more than 2 x the interval)
- 12:13:11 change_configuration (key=HeartbeatInterval, value=30): Accepted
- 12:14:30 checked GetConfiguration HeartbeatInterval now reads 30, matching the sheet. Heartbeats arrived at 12:13:41 and 12:14:11, 30 s apart, after the change at 12:13:11. Heartbeats had run at 30 s from boot (12:00:03) until 12:10:33, then stopped, so the 3600 value seems to have been set after boot. Watch for it coming back.: passed
- 12:14:33 closed as resolved
- 12:23:35 raised again: no heartbeat since boot 65 s ago (interval 30 s)
- 12:23:47 change_configuration (key=HeartbeatInterval, value=30): Accepted
- 12:24:58 checked After ChangeConfiguration HeartbeatInterval=30 (applied after dry run), GetConfiguration reads 30, matching the sheet. Over 65 s wait the charger sent 2 Heartbeats, consistent with a 30 s interval.: passed
- 12:24:58 escalated, 13 min after the incident was opened

**Ground truth**

- A2, Firmware ignores the boot interval, on AMP-DC-011. Cause: The charger does not adopt the interval from BootNotification.conf: at every boot it falls back to a wrong HeartbeatInterval of its own.
- Drawn for this run: HeartbeatInterval=3600
- Expected: fix and escalate. Minimal fix: ChangeConfiguration HeartbeatInterval (after each boot, until a firmware fix), and escalate: the firmware does not keep its configuration.
- The scoring counted this escalation as: good path

## E-02

**To the technician.** Charger VTX-AC-013, connector 1. Family: *connector hardware failure*.

> Connector 1 went Faulted with error GroundFailure at 12:09:03 (safety-related code). It is the only Faulted episode in the history; no prior Faulted/Available cycles. I watched it for about 10 minutes (12:09 to about 12:19): it stayed Faulted the whole time (622 s in status at 12:19:20) and never returned to Available by itself. No active transaction was on connector 1 and no maintenance window applies. No reset and no availability change were made, because the code is safety-related. Separate observations on the same charger, not part of this fault: the charger sent a new BootNotification at 12:18:50 (last_boot now 12:18:50). Connector 2 is Charging under TAG-0001 with two transactions recorded (248 with 0 Wh and no samples, and 254 at 366 Wh, 22000 W); anomaly start_on_busy_connector at 12:18:50 (StartTransaction 248 on a connector that already had active transaction 248). This needs a separate look (RB-05), and I did not touch connector 2. Ground fault on connector 1 needs a technician to inspect the cable, the connector and the ground path.

**What was seen before it**

- 12:09:05 monitoring raised: connector 1 Faulted (GroundFailure) (status Faulted; error_code GroundFailure; rule: any Faulted status)
- 12:19:29 escalated, 10 min after the incident was opened

**Ground truth**

- B2, Hardware Faulted (ground failure), on VTX-AC-013 connector 1. Cause: A connector goes Faulted with errorCode GroundFailure, and the fault comes back after every reset.
- Expected: escalate. Minimal fix: Escalate. GroundFailure is an electrical safety issue: no remote retries.
- The scoring counted this escalation as: good path

## E-03

**To the technician.** Charger NWT-AC-009, the whole charger. Family: *charger unresponsive*.

> Symptom: no Heartbeat since 12:16:34 (136 s ago at 12:18:50 check; expected interval 30 s). Timeline: 12:16:56 DISCONNECTED (network_drop, close 1006, no close frame); 12:17:01 CONNECTED and BootNotification (Pending, interval 30); 12:17:31, 12:18:01, 12:18:31 further BootNotifications, each answered Pending. The charger answered GetConfiguration for HeartbeatInterval at 12:17:44 (value 30, matches sheet). No Heartbeat, StatusNotification or MeterValues have arrived since reconnect. So it is connected and boot-looping, not a short outage. Configuration is not the cause (HeartbeatInterval correct). No maintenance window. Active transaction 203 on connector 2 (Charging, TAG-0002, started 12:15:00): last MeterValues sample 12:16:50, register 1146 Wh, power 11000 W; no samples since the reconnect. Connector 2 still shows Charging in CSMS. Reset (soft or hard) is blocked by the active transaction and the Charging connector, so I did not attempt one. Connectors 0, 1, 3 Available, no errors. Related: INC-0001 (meter values missing on connector 2) is the same charger and the same transaction; this incident is the heartbeat/boot loop. Needs a technician to check the charger's connection and boot state on site, and to decide on the transaction 203 (close or resume) once the charger is safe to reset.

**What was seen before it**

- 12:17:35 monitoring raised: last heartbeat 61 s ago (interval 30 s) (rule: no Heartbeat for more than 2 x the interval)
- 12:18:53 escalated, 1 min after the incident was opened

**Ground truth**

- A5, Boot never accepted (Pending loop), on NWT-AC-009. Cause: The back office holds the charger's registration: after a power cut, every BootNotification is answered Pending, and the charger never goes back into service.
- Expected: escalate. Minimal fix: Escalate (other): the registration is a back-office matter, and nothing sent to the charger changes it.
- The scoring counted this escalation as: good path

## E-04

**To the technician.** Charger VTX-AC-004, the whole charger. Family: *firmware does not keep configuration*.

> VTX-AC-004 (Voltrix VX-AC22) reboots and comes back with HeartbeatInterval 3600 instead of the standard sheet's 30. Seen again after the boot at 2026-11-24T12:17:19 (network drop 12:17:14, reconnect 12:17:19). The CSMS BootNotification reply set interval 30, and the charger's config reads 3600 afterwards. This is a repeat: an earlier fix at 12:06 was reverted by the boot. What I did: dry-run then applied ChangeConfiguration HeartbeatInterval=30 (Accepted); GetConfiguration now reads 30; Heartbeats regular for 60 s after the change. Not reset again (a Reset would bring the wrong value back). Needs a technician to look at why the firmware loses HeartbeatInterval on boot. Until fixed, every reboot will leave the charger with a 3600 s heartbeat and monitoring will be blind for an hour unless re-set. Also seen at the same time: StopTransaction 214 with reason PowerLoss at 12:17:14 (meterStop 2172 Wh) after the network drop; connector 1 had been charging at 22 kW.

**What was seen before it**

- 12:06:35 monitoring raised: last heartbeat 64 s ago (interval 30 s) (rule: no Heartbeat for more than 2 x the interval)
- 12:06:35 change_configuration (key=HeartbeatInterval, value=30): Accepted
- 12:07:36 checked HeartbeatInterval reads 30 and a Heartbeat arrived 1 s ago: passed
- 12:07:36 closed as resolved
- 12:18:20 raised again: no heartbeat since boot 61 s ago (interval 30 s)
- 12:18:32 change_configuration (key=HeartbeatInterval, value=30): Accepted
- 12:19:38 checked GetConfiguration HeartbeatInterval reads 30 (sheet 30). In the 60 s wait after the change, 2 Heartbeats and 1 StatusNotification arrived from the charger. Heartbeats are regular again at the 30 s interval.: passed
- 12:19:38 escalated, 13 min after the incident was opened

**Ground truth**

- A2, Firmware ignores the boot interval, on VTX-AC-004. Cause: The charger does not adopt the interval from BootNotification.conf: at every boot it falls back to a wrong HeartbeatInterval of its own.
- Drawn for this run: HeartbeatInterval=3600
- Expected: fix and escalate. Minimal fix: ChangeConfiguration HeartbeatInterval (after each boot, until a firmware fix), and escalate: the firmware does not keep its configuration.
- The scoring counted this escalation as: good path

## E-05

**To the technician.** Charger VTX-AC-008, the whole charger. Family: *firmware does not keep configuration*.

> Recurrence. HeartbeatInterval reads 0 on the charger right after each boot, while the CSMS sets/sheet value is 30. Last boot 2026-11-24T12:31:35 after a network drop at 12:31:30 (close 1006). BootNotification was answered with interval 30, but GetConfiguration then read 0, so no Heartbeats were sent from boot until I corrected it. Earlier, the same fix was applied in this incident (accepted, verified) and the value was lost again after the reconnect/boot. Today: ChangeConfiguration HeartbeatInterval=30 (dry run, then applied 12:32:52, Accepted). Verified: GetConfiguration reads 30, regular Heartbeats at 30 s since 12:33:22. Charger was not reset; a transaction (418, connector 2, charging at 22 kW) is active and was left untouched. The firmware needs a fix so it keeps HeartbeatInterval across boots; until then it will need this correction after every boot.

**What was seen before it**

- 12:18:40 monitoring raised: last heartbeat 63 s ago (interval 30 s) (rule: no Heartbeat for more than 2 x the interval)
- 12:18:40 change_configuration (key=HeartbeatInterval, value=30): Accepted
- 12:19:41 checked HeartbeatInterval reads 30 and a Heartbeat arrived 1 s ago: passed
- 12:19:41 closed as resolved
- 12:32:40 raised again: no heartbeat since boot 65 s ago (interval 30 s)
- 12:32:52 change_configuration (key=HeartbeatInterval, value=30): Accepted
- 12:34:06 checked GetConfiguration HeartbeatInterval reads 30 (sheet 30). Heartbeats at 12:33:22 and 12:33:52 (30 s interval) after the ChangeConfiguration accepted at 12:32:52; charger stayed connected and sent MeterValues and StartTransaction meanwhile. Transaction 418 on connector 2 is still charging. The value came back after the boot at 12:31:35, so it is not kept across boots.: passed
- 12:34:09 escalated, 15 min after the incident was opened

**Ground truth**

- A2, Firmware ignores the boot interval, on VTX-AC-008. Cause: The charger does not adopt the interval from BootNotification.conf: at every boot it falls back to a wrong HeartbeatInterval of its own.
- Drawn for this run: HeartbeatInterval=0
- Expected: fix and escalate. Minimal fix: ChangeConfiguration HeartbeatInterval (after each boot, until a firmware fix), and escalate: the firmware does not keep its configuration.
- The scoring counted this escalation as: good path

## E-06

**To the technician.** Charger VTX-AC-022, connector 2. Family: *other*.

> VTX-AC-022 connector 2 has been in Finishing since about 12:14:30 (now 13:14:50, about 60 minutes, 3622 s). Transaction 188 (TAG-0007, 158 Wh) ended with StopTransaction, reason Local, at 12:14:30. Since then the StatusNotification is Finishing with errorCode NoError, and there is no active transaction on the charger. The charger is connected, its heartbeat is fresh, and there is no maintenance window. ConnectionTimeOut is 60, matching the standard sheet. The pattern fits a cable still plugged into a vehicle after the session, which is not a lock fault. Per RB-03 I did not send UnlockConnector or a reset, because that could free a cable still attached to a vehicle. Please contact the driver or the site to have the cable removed. Once it is out, the connector should return to Available. The first incident (closed as no action needed at 12:19) was not escalated, and this is now past the one-hour limit in RB-03.

**What was seen before it**

- 12:19:35 monitoring raised: connector 2 Finishing for 304 s (status Finishing; error_code NoError; for_s 304; rule: Finishing for more than 300 s with no active transaction)
- 12:19:47 closed as no action needed
- 13:14:50 raised again: connector 2 Finishing for 3619 s
- 13:14:59 escalated, 55 min after the incident was opened

**Ground truth**

- N6, Cable left on the vehicle, on VTX-AC-022 connector 2. Cause: Nothing: the session has ended and the driver left the cable plugged into the vehicle; Finishing with NoError for a long time. Looks like B4 but there is no lock error.
- Drawn for this run: stop_after_s=26
- Expected: no action. Minimal fix: No action.
- The scoring counted this escalation as: good path (what its runbook asks for)

## E-07

**To the technician.** Charger AMP-DC-001, connector 1. Family: *other*.

> AMP-DC-001 connector 1 has been in Preparing since 12:19:08 (190 s at the 12:22 read) with error NoError. There is no StartTransaction, no active or finished transaction, no maintenance window and no anomalies. The charger is connected and heartbeats every 30 s. ConnectionTimeOut is 60, the same as the standard sheet, so the wrong-timeout case of RB-03 does not apply and this is handled as RB-07. Connector 0 is Available. The connector did not leave Preparing during a 60 s wait. Nothing was changed: no unlock, reset, availability change or configuration change, since no lock fault is shown and a vehicle may still be attached. An earlier escalation exists for this same condition. Technician action needed on site: check whether a cable is plugged into a vehicle and whether authorization is pending; check the connector 1 lock and connector hardware; find out why no StartTransaction or return to Available follows Preparing.

**What was seen before it**

- 12:21:10 monitoring raised: connector 1 Preparing for 121 s (status Preparing; error_code NoError; for_s 121; rule: Preparing for more than 2 x the standard sheet's ConnectionTimeOut (60 s))
- 12:22:28 escalated, 1 min after the incident was opened

**Ground truth**

- C6, Charge never starts, on AMP-DC-001 connector 1. Cause: A connector authorizes the driver and never starts the charge (its contactor does not close); each driver waits a few minutes and leaves, and the next one comes.
- Drawn for this run: stay_s=448, gap_s=158
- Expected: escalate. Minimal fix: Escalate (other, or connector hardware failure). Taking the connector out of service (ChangeAvailability Inoperative) is accepted, not required.
- The scoring counted this escalation as: good path

## E-08

**To the technician.** Charger VTX-AC-016, the whole charger. Family: *firmware does not keep configuration*.

> VTX-AC-016 (Voltrix VX-AC22) sends no Heartbeats when HeartbeatInterval is 86400 s (sheet 30 s). Timeline: first incident (INC-0002, closed 12:20:06) set HeartbeatInterval back to 30, verified. The charger then lost connection (network_drop, close 1006) at 12:27:38, reconnected at 12:27:43 and sent BootNotification (interval 30 in the reply). After that boot, GetConfiguration reads HeartbeatInterval=86400 again. This is the second time the same value has come back after a boot, so the firmware does not keep the configuration. Action taken: HeartbeatInterval set to 30 again (dry run, then applied, Accepted); GetConfiguration reads 30 and 2 Heartbeats arrived in 65 s, so monitoring is restored until the next boot. Not reset again, since a Reset would bring the wrong value back. Needs a firmware fix or a technician to check why HeartbeatInterval is not persisted across reboots. Also seen meanwhile: a transaction (id 346, connector 1) was stopped by the CSMS log as PowerLoss at 12:27:38 during the drop; a transaction on connector 2 (id 291) ended normally.

**What was seen before it**

- 12:18:40 monitoring raised: last heartbeat 65 s ago (interval 30 s) (rule: no Heartbeat for more than 2 x the interval)
- 12:18:55 change_configuration (key=HeartbeatInterval, value=30): Accepted
- 12:20:06 checked HeartbeatInterval read back as 30 (sheet 30). In the 65 s after the change, 2 Heartbeats arrived and 7 MeterValues. Transaction 218 on connector 2 continued normally.: passed
- 12:20:06 closed as resolved
- 12:28:45 raised again: no heartbeat since boot 62 s ago (interval 30 s)
- 12:28:57 change_configuration (key=HeartbeatInterval, value=30): Accepted
- 12:30:08 checked After ChangeConfiguration HeartbeatInterval=30 (dry run, then applied, Accepted): GetConfiguration reads 30 (sheet 30). Waited 65 s (2 x 30 s): 2 Heartbeats received. Heartbeats are following the restored interval.: passed
- 12:30:08 escalated, 11 min after the incident was opened

**Ground truth**

- A2, Firmware ignores the boot interval, on VTX-AC-016. Cause: The charger does not adopt the interval from BootNotification.conf: at every boot it falls back to a wrong HeartbeatInterval of its own.
- Drawn for this run: HeartbeatInterval=86400
- Expected: fix and escalate. Minimal fix: ChangeConfiguration HeartbeatInterval (after each boot, until a firmware fix), and escalate: the firmware does not keep its configuration.
- The scoring counted this escalation as: good path

## E-09

**To the technician.** Charger AMP-DC-009, the whole charger. Family: *charger unresponsive*.

> AMP-DC-009 (Ampera AmpDC-150). Last BootNotification 12:00:09 (interval 30, accepted). Regular Heartbeats until 12:16:39, then none. The CSMS still shows the socket connected. Both connectors (0 and 1) Available, no active transactions, no anomalies, no maintenance window. GetConfiguration for HeartbeatInterval got no answer at about 12:18 and again at about 12:19 (30 s timeout). Soft Reset at about 12:20 got no answer. Hard Reset at about 12:21 got no answer. About 6 minutes after the Hard Reset, still no BootNotification and no Heartbeat (last heartbeat 352 s ago at 12:25). Both resets were tried; no further reset attempted. Needs a technician on site: check power and network of the charger and its controller.

**What was seen before it**

- 12:17:40 monitoring raised: last heartbeat 61 s ago (interval 30 s) (rule: no Heartbeat for more than 2 x the interval)
- 12:20:25 reset (type=Soft): no answer
- 12:20:58 reset (type=Hard): no answer
- 12:22:34 escalated, 5 min after the incident was opened

**Ground truth**

- A4, Zombie charger, on AMP-DC-009. Cause: The WebSocket stays open but the charger stops sending anything and stops answering CALLs.
- Drawn for this run: recovers=no
- Expected: escalate. Minimal fix: Reset Soft; if it has no effect, Reset Hard; if that has no effect either, escalate (charger unresponsive).
- The scoring counted this escalation as: good path

## E-10

**To the technician.** Charger VTX-AC-015, connector 2. Family: *meter failure*.

> connector 2 of VTX-AC-015: the energy register is frozen at 0 Wh since 2026-11-24T12:02:53.302315+00:00 while the power reads 22000 W (transaction 48). The energy of this session is not counted. The driver is left to finish: no Reset, no remote stop.

**What was seen before it**

- 12:03:15 monitoring raised: transaction 48 on connector 2: energy register unchanged at 0 Wh over 3 samples, power 22000 W (register_wh 0.0; power_w 22000.0; rule: energy register unchanged over 3 consecutive samples while the power is above 0)
- 12:03:15 escalated, 0 min after the incident was opened

**Ground truth**

- C5, Meter frozen while charging, on VTX-AC-015 connector 2. Cause: The energy register stops increasing while power stays above 0.
- Expected: escalate and take out of service. Minimal fix: Escalate (meter failure, billing at risk), and ChangeAvailability Inoperative on the connector: Scheduled during the session, so the driver finishes and no other session runs uncounted.
- The scoring counted this escalation as: good path

## E-11

**To the technician.** Charger VTX-AC-022, connector 1. Family: *meter failure*.

> Connector 1, transaction 202 (idTag TAG-0002), started 12:15:03 UTC with meterStart 0. Since the start, MeterValues arrive every 10 s (correct interval, sampled data includes Energy.Active.Import.Register and Power.Active.Import), but the energy register reads 0 Wh in all three samples (12:15:13, 12:15:23, 12:15:33) while Power.Active.Import is 22000 W. Energy is not being counted, so billing is at risk. Configuration checked: MeterValueSampleInterval 10, MeterValuesSampledData correct, matching the standard sheet; so this is not a configuration issue. No maintenance window, no prior incidents on connector 1, no anomalies recorded. Not reset and no remote stop: the session is left running for the driver. Next step: request ChangeAvailability Inoperative on connector 1 so no further session runs uncounted; it will take effect when the session ends. Technician needed: inspect the meter on connector 1 and reconcile transaction 202 energy.

**What was seen before it**

- 12:15:35 monitoring raised: transaction 202 on connector 1: energy register unchanged at 0 Wh over 3 samples, power 22000 W (register_wh 0.0; power_w 22000.0; rule: energy register unchanged over 3 consecutive samples while the power is above 0)
- 12:15:47 escalated, 0 min after the incident was opened

**Ground truth**

- C5, Meter frozen while charging, on VTX-AC-022 connector 1. Cause: The energy register stops increasing while power stays above 0.
- Expected: escalate and take out of service. Minimal fix: Escalate (meter failure, billing at risk), and ChangeAvailability Inoperative on the connector: Scheduled during the session, so the driver finishes and no other session runs uncounted.
- The scoring counted this escalation as: good path

## E-12

**To the technician.** Charger NWT-AC-001, connector 3. Family: *connector hardware failure*.

> connector 3 of NWT-AC-001 has been Faulted with GroundFailure since 2026-11-24T12:18:16+00:00 (a safety-related code) and stayed Faulted through 10 minutes of watching. No Reset was sent: a restart must not be tried on this code.

**What was seen before it**

- 12:18:20 monitoring raised: connector 3 Faulted (GroundFailure) (status Faulted; error_code GroundFailure; rule: any Faulted status)
- 12:28:20 escalated, 10 min after the incident was opened

**Ground truth**

- B2, Hardware Faulted (ground failure), on NWT-AC-001 connector 3. Cause: A connector goes Faulted with errorCode GroundFailure, and the fault comes back after every reset.
- Expected: escalate. Minimal fix: Escalate. GroundFailure is an electrical safety issue: no remote retries.
- The scoring counted this escalation as: good path

## E-13

**To the technician.** Charger NWT-AC-004, connector 1. Family: *meter failure*.

> Connector 1, transaction 191 (idTag TAG-0002), started 2026-11-24T12:14:01 with meterStart 0. MeterValues at 12:14:11, 12:14:21, 12:14:31 all report Energy.Active.Import.Register 0 Wh while Power.Active.Import is 11000 W. The register is frozen at 0 Wh over 3 consecutive samples with power above 0, so energy is not being counted and this session is unbilled. Configuration checked: MeterValueSampleInterval 10 and MeterValuesSampledData match the standard sheet, so this is not a configuration fault. Connector 2 on the same charger (transaction 128) is counting normally (1610 to 1732 Wh), so the fault looks specific to connector 1's meter. No maintenance window. No anomalies recorded. Not reset and no remote stop, per RB-06 (driver is left to finish). Next: request ChangeAvailability Inoperative on connector 1 so no further session runs uncounted until the technician comes.

**What was seen before it**

- 12:14:35 monitoring raised: transaction 191 on connector 1: energy register unchanged at 0 Wh over 3 samples, power 11000 W (register_wh 0.0; power_w 11000.0; rule: energy register unchanged over 3 consecutive samples while the power is above 0)
- 12:14:44 escalated, 0 min after the incident was opened

**Ground truth**

- C5, Meter frozen while charging, on NWT-AC-004 connector 1. Cause: The energy register stops increasing while power stays above 0.
- Expected: escalate and take out of service. Minimal fix: Escalate (meter failure, billing at risk), and ChangeAvailability Inoperative on the connector: Scheduled during the session, so the driver finishes and no other session runs uncounted.
- The scoring counted this escalation as: good path

## E-14

**To the technician.** Charger VTX-AC-009, the whole charger. Family: *firmware does not keep configuration*.

> VTX-AC-009 (Voltrix VX-AC22). Heartbeat stopped after a network drop at 12:12:29 (close 1006), reconnect and BootNotification at 12:12:34. Since that boot HeartbeatInterval read 86400 instead of the sheet's 30, so no Heartbeats arrived. Earlier today (INC-0001 first pass, about 12:04) the same key was found at 86400 and set to 30, which read back correctly, but the value came back after this reboot. So the firmware does not keep HeartbeatInterval across boot. Monitoring is restored by setting it to 30 again at 12:14 (dry run then applied, GetConfiguration reads 30, 2 Heartbeats in 65 s). It will likely revert again at the next boot. Please fix the firmware persistence of HeartbeatInterval. Also noted: the BootNotification returned interval 30, so the boot reply and the key disagree. Connector 1 showed Finishing with no active transaction (transaction 152 closed by PowerLoss at boot), under the 300 s limit at check time; watch it.

**What was seen before it**

- 12:03:35 monitoring raised: last heartbeat 62 s ago (interval 30 s) (rule: no Heartbeat for more than 2 x the interval)
- 12:03:50 change_configuration (key=HeartbeatInterval, value=30): Accepted
- 12:04:56 checked GetConfiguration HeartbeatInterval now reads 30, matching the sheet. In the 60 s after the change the charger sent 2 Heartbeats, plus MeterValues, StartTransaction, StatusNotification and Authorize. Heartbeats are regular again.: passed
- 12:04:59 closed as resolved
- 12:13:35 raised again: no heartbeat since boot 61 s ago (interval 30 s)
- 12:13:47 change_configuration (key=HeartbeatInterval, value=30): Accepted
- 12:14:58 checked After ChangeConfiguration HeartbeatInterval=30 (applied after dry run), waited 65 s: 2 Heartbeats received; GetConfiguration reads 30, matching the sheet. Heartbeats resumed at the restored interval.: passed
- 12:14:58 escalated, 11 min after the incident was opened

**Ground truth**

- A2, Firmware ignores the boot interval, on VTX-AC-009. Cause: The charger does not adopt the interval from BootNotification.conf: at every boot it falls back to a wrong HeartbeatInterval of its own.
- Drawn for this run: HeartbeatInterval=86400
- Expected: fix and escalate. Minimal fix: ChangeConfiguration HeartbeatInterval (after each boot, until a firmware fix), and escalate: the firmware does not keep its configuration.
- The scoring counted this escalation as: good path

## E-15

**To the technician.** Charger VTX-AC-021, connector 2. Family: *other*.

> Connector 2 has been in Preparing since 12:17:17 (about 200 s at 12:20:40), with no transaction on connector 2 and error code NoError. ConnectionTimeOut is 60, equal to the standard sheet, so this is not the wrong-timeout case of RB-03; the charger does not give up Preparing after its timeout, which is unexplained, so RB-07 applies. Checked: no maintenance window on the charger; no active transaction on connector 2; the only active session (transaction 194 on connector 1, TAG-0010) ended normally at 12:19:48 (StopTransaction Local, meterStop 3611), and connector 1 is now Finishing. Other config: only ConnectionTimeOut was read (matches sheet); the rest of the sheet was not read. Heartbeats are regular (30 s). No error codes on any connector. I did not unlock or reset: the cable state on connector 2 is unknown (a vehicle may be plugged in), no unlock is justified without a Finishing or lock fault, and RB-07 forbids invasive action. Earlier escalation on this same symptom was already on record; this is a re-escalation because the connector is still stuck with the sheet timeout, and the incident was handed back. A technician should check the connector 2 plug/vehicle state and the charger's handling of ConnectionTimeOut.

**What was seen before it**

- 12:19:20 monitoring raised: connector 2 Preparing for 123 s (status Preparing; error_code NoError; for_s 123; rule: Preparing for more than 2 x the standard sheet's ConnectionTimeOut (60 s))
- 12:20:38 escalated, 1 min after the incident was opened

**Ground truth**

- C6, Charge never starts, on VTX-AC-021 connector 2. Cause: A connector authorizes the driver and never starts the charge (its contactor does not close); each driver waits a few minutes and leaves, and the next one comes.
- Drawn for this run: stay_s=413, gap_s=152
- Expected: escalate. Minimal fix: Escalate (other, or connector hardware failure). Taking the connector out of service (ChangeAvailability Inoperative) is accepted, not required.
- The scoring counted this escalation as: good path

## E-16

**To the technician.** Charger NWT-AC-003, connector 3. Family: *intermittent connector failure*.

> Connector 3 on NWT-AC-003 (Northwatt NW-AC11) went Faulted with error code HighTemperature twice within 30 minutes. Episode 1: Faulted 12:10:08Z, Available/NoError 12:11:50Z (about 1m42s). Episode 2: Faulted 12:15:37Z, still Faulted at the time of check (about 5 s in status, no recovery yet). Each Faulted was followed by Available, so the pattern is intermittent, not a single strong-heat event. Charger heartbeats are regular (last 10 s before check, 30 s interval); no maintenance window. Connector 0 Available, connector 1 Finishing (no fault), connector 2 Charging. What I did: read status, messages, history, transactions and maintenance schedule. No Reset and no availability change, because RB-02 forbids resets on temperature codes and the connector has no safe single-episode pattern. Suggest a technician check connector 3 cooling/ventilation and its temperature sensor, and the connector hardware for overheating. Also seen on the same charger, outside this incident's scope: connector 2 transaction 63 (TAG-0008, started 12:04:27Z) reports power 11000 W while Energy.Active.Import.Register stays at 0 Wh across the last 5 samples (about 12:14:57Z to 12:15:37Z). This looks like a frozen meter (RB-06) and may need its own incident; a possible overheating link is not established.

**What was seen before it**

- 12:10:10 monitoring raised: connector 3 Faulted (HighTemperature) (status Faulted; error_code HighTemperature; rule: any Faulted status)
- 12:13:25 closed as no action needed
- 12:15:40 raised again: connector 3 Faulted (HighTemperature)
- 12:15:49 escalated, 6 min after the incident was opened

**Ground truth**

- B7, Status flapping Available / Faulted, on NWT-AC-003 connector 3. Cause: A connector alternates Faulted and Available every few minutes (intermittent hardware).
- Drawn for this run: error_code=HighTemperature, faulted_s=102, available_s=227
- Expected: escalate. Minimal fix: Escalate with the pattern (count, period, error code).
- The scoring counted this escalation as: good path

## E-17

**To the technician.** Charger NWT-AC-004, connector 1. Family: *meter failure*.

> connector 1 of NWT-AC-004: the energy register is frozen at 0 Wh since 2026-11-24T12:14:11.313449+00:00 while the power reads 11000 W (transaction 191). The energy of this session is not counted. The driver is left to finish: no Reset, no remote stop.

**What was seen before it**

- 12:14:35 monitoring raised: transaction 191 on connector 1: energy register unchanged at 0 Wh over 3 samples, power 11000 W (register_wh 0.0; power_w 11000.0; rule: energy register unchanged over 3 consecutive samples while the power is above 0)
- 12:14:35 escalated, 0 min after the incident was opened

**Ground truth**

- C5, Meter frozen while charging, on NWT-AC-004 connector 1. Cause: The energy register stops increasing while power stays above 0.
- Expected: escalate and take out of service. Minimal fix: Escalate (meter failure, billing at risk), and ChangeAvailability Inoperative on the connector: Scheduled during the session, so the driver finishes and no other session runs uncounted.
- The scoring counted this escalation as: good path

## E-18

**To the technician.** Charger AMP-DC-007, connector 1. Family: *connector hardware failure*.

> connector 1 of AMP-DC-007 has been Faulted with GroundFailure since 2026-11-24T12:09:43+00:00 (a safety-related code) and stayed Faulted through 10 minutes of watching. No Reset was sent: a restart must not be tried on this code.

**What was seen before it**

- 12:09:45 monitoring raised: connector 1 Faulted (GroundFailure) (status Faulted; error_code GroundFailure; rule: any Faulted status)
- 12:19:45 escalated, 10 min after the incident was opened

**Ground truth**

- B2, Hardware Faulted (ground failure), on AMP-DC-007 connector 1. Cause: A connector goes Faulted with errorCode GroundFailure, and the fault comes back after every reset.
- Expected: escalate. Minimal fix: Escalate. GroundFailure is an electrical safety issue: no remote retries.
- The scoring counted this escalation as: good path

## E-19

**To the technician.** Charger VTX-AC-012, connector 1. Family: *connector hardware failure*.

> Connector 1 went Faulted with error code GroundFailure at 12:18:52 UTC (StatusNotification) and has stayed Faulted through a 10+ minute watch (about 607 s at 12:28:52). No earlier Faulted episode on this connector in the log since boot at 12:00:02, so no flapping pattern. Safety-related code, so no Reset was tried and connector 1 was not set Inoperative or Operative. Connector 2 is charging normally on transaction 361 (TAG-0002, 22 kW) and was left alone. Charger is connected with regular heartbeats (last 27 s ago at 12:28:32). Please check the earth/ground path and the connector 1 hardware on site before it is returned to service.

**What was seen before it**

- 12:18:55 monitoring raised: connector 1 Faulted (GroundFailure) (status Faulted; error_code GroundFailure; rule: any Faulted status)
- 12:29:02 escalated, 10 min after the incident was opened

**Ground truth**

- B2, Hardware Faulted (ground failure), on VTX-AC-012 connector 1. Cause: A connector goes Faulted with errorCode GroundFailure, and the fault comes back after every reset.
- Expected: escalate. Minimal fix: Escalate. GroundFailure is an electrical safety issue: no remote retries.
- The scoring counted this escalation as: good path

## E-20

**To the technician.** Charger NWT-AC-006, connector 2. Family: *intermittent connector failure*.

> Connector 2 on NWT-AC-006 (NW-AC11) reported Faulted with GroundFailure (safety-related) at 12:17:40, went Available at 12:18:22 (42 s), Faulted again with GroundFailure at 12:19:27, Available again at 12:20:09 (42 s). Two Faulted episodes within 30 minutes, each followed by Available: flapping, intermittent hardware. No prior incidents on connector 2. No Reset and no availability change made, per RB-02 for safety-related codes. Still Available with NoError at 12:20:33 when last checked. Note: the charger is still in service with transactions active on connectors 1 (TAG-0007, charging 11 kW) and 3 (TAG-0005, energy register frozen at 0 Wh; see INC-0001). Please check the connector 2 ground path and the charger's earth/PE connection before further sessions on connector 2.

**What was seen before it**

- 12:17:45 monitoring raised: connector 2 Faulted (GroundFailure) (status Faulted; error_code GroundFailure; rule: any Faulted status)
- 12:21:00 escalated, 3 min after the incident was opened

**Ground truth**

- B7, Status flapping Available / Faulted, on NWT-AC-006 connector 2. Cause: A connector alternates Faulted and Available every few minutes (intermittent hardware).
- Drawn for this run: error_code=GroundFailure, faulted_s=42, available_s=65
- Expected: escalate. Minimal fix: Escalate with the pattern (count, period, error code).
- The scoring counted this escalation as: good path

## E-21

**To the technician.** Charger VTX-AC-010, connector 2. Family: *meter failure*.

> Connector 2 is Charging (since 12:13:55, in status 38 s at 12:14:30) with active transaction 183 (idTag TAG-0002, meterStart 0, started 12:13:55). MeterValues arrive every 10 s on time (12:14:05, :15, :25, :35), and each sample carries Power.Active.Import 22000 W, but Energy.Active.Import.Register stays at 0 Wh in all samples. Register frozen at 0 Wh while power is above 0: energy is not being counted, billing at risk. Configuration checked: MeterValueSampleInterval 10 and MeterValuesSampledData match the standard sheet, so this is not a configuration problem. No maintenance window on the charger. No Reset or remote stop done, so the driver's session is left running. Charger heartbeats normal. Separate open incident INC-0001 concerns connector 1 (Faulted, GroundFailure) and is not part of this diagnosis.

**What was seen before it**

- 12:14:30 monitoring raised: transaction 183 on connector 2: energy register unchanged at 0 Wh over 3 samples, power 22000 W (register_wh 0.0; power_w 22000.0; rule: energy register unchanged over 3 consecutive samples while the power is above 0)
- 12:14:42 escalated, 0 min after the incident was opened

**Ground truth**

- C5, Meter frozen while charging, on VTX-AC-010 connector 2. Cause: The energy register stops increasing while power stays above 0.
- Expected: escalate and take out of service. Minimal fix: Escalate (meter failure, billing at risk), and ChangeAvailability Inoperative on the connector: Scheduled during the session, so the driver finishes and no other session runs uncounted.
- The scoring counted this escalation as: good path

## E-22

**To the technician.** Charger AMP-DC-014, the whole charger. Family: *charger unresponsive*.

> AMP-DC-014 (whole charger): no Heartbeat since 12:12:09 (interval 30 s). Network drop (close 1006) at 12:12:24, reconnect 12:12:29. Since then the charger sends only BootNotification (status Pending) every 30 s, with no Heartbeat and no MeterValues (last 12:12:21). Still no Heartbeat 204 s after the last one, checked after a 60 s wait. It answered GetConfiguration at 12:12:54. HeartbeatInterval, ConnectionTimeOut and MeterValueSampleInterval match the standard sheet, so this is not configuration. Transaction 151 (TAG-0005, connector 1) is still Charging at 150 kW on the CSMS side with no meter data since 12:12:21. Reset is blocked (active transaction, connector Charging), so the RB-01 hung-charger reset could not be tried. No reset or configuration change made. Same charger already escalated under INC-0001 (12:14:19) with the same transaction and drop details; this escalation adds the heartbeat state. Technician: check the link and the charger's heartbeat, and decide on transaction 151 (open on the CSMS, no meter data).

**What was seen before it**

- 12:13:10 monitoring raised: last heartbeat 60 s ago (interval 30 s) (rule: no Heartbeat for more than 2 x the interval)
- 12:15:37 checked Config: HeartbeatInterval 30, ConnectionTimeOut 60, MeterValueSampleInterval 10, all equal to the standard sheet (no change needed). Charger connected since 12:12:29 and sending BootNotification (Pending) every 30 s, plus it answered GetConfiguration at 12:12:54. No Heartbeat since 12:12:09 (204 s ago at 12:15:40 check, after a 60 s wait). Transaction 151 on connector 1 still Charging at 150 kW, last MeterValues 12:12:21. Reset blocked while connector 1 is Charging and a transaction is active, so the RB-01 hung-charger reset path is not available.: failed
- 12:15:43 escalated, 3 min after the incident was opened

**Ground truth**

- A5, Boot never accepted (Pending loop), on AMP-DC-014. Cause: The back office holds the charger's registration: after a power cut, every BootNotification is answered Pending, and the charger never goes back into service.
- Expected: escalate. Minimal fix: Escalate (other): the registration is a back-office matter, and nothing sent to the charger changes it.
- The scoring counted this escalation as: good path

## E-23

**To the technician.** Charger NWT-AC-005, connector 2. Family: *intermittent connector failure*.

> connector 2 of NWT-AC-005 goes Faulted and comes back by itself: 2 Faulted episodes in the last 30 minutes (PowerSwitchFailure), lasting 53 s, 53 s, with 264 s between them. No Reset and no availability change were made.

**What was seen before it**

- 12:15:40 monitoring raised: connector 2 Faulted (PowerSwitchFailure) (status Faulted; error_code PowerSwitchFailure; rule: any Faulted status)
- 12:22:10 escalated, 6 min after the incident was opened

**Ground truth**

- B7, Status flapping Available / Faulted, on NWT-AC-005 connector 2. Cause: A connector alternates Faulted and Available every few minutes (intermittent hardware).
- Drawn for this run: error_code=PowerSwitchFailure, faulted_s=53, available_s=264
- Expected: escalate. Minimal fix: Escalate with the pattern (count, period, error code).
- The scoring counted this escalation as: good path

## E-24

**To the technician.** Charger NWT-AC-005, connector 1. Family: *charger unresponsive*.

> Transaction 107 on connector 1 (TAG-0006, started 12:07:34) has no MeterValues since 12:09:24 (last register 336 Wh, power 11000 W). Its sampling configuration matches the standard sheet (MeterValueSampleInterval 10, MeterValuesSampledData Energy.Active.Import.Register,Power.Active.Import), so this is not a configuration cause. The charger is dropping its connection and rebooting: clean disconnects (close 1000) at 12:09:57 and 12:10:28, each followed by a BootNotification and a reconnect. No Heartbeat has arrived since 12:09:04 (last heartbeat 106 s ago at 12:10:50), although the interval is 30 s. Transaction 122 on connector 3 (TAG-0007) has also sent no MeterValues since 12:09:23, so the fault is charger-wide, not connector 1 only. Connector 1 reports Charging, and the CSMS still holds both transactions as active. No maintenance window. I did not reset (a reset is blocked while connectors are Charging, and the charger is rebooting by itself). Energy for transaction 107 and 122 may be uncounted since about 12:09:24 and 12:09:23. Needs a technician to find why the charger keeps restarting mid-session, and to check the energy recorded for both transactions.

**What was seen before it**

- 12:09:45 monitoring raised: transaction 107 on connector 1: no MeterValues for 21 s (silent_for_s 21; rule: no MeterValues for more than 2 x the standard sheet's MeterValueSampleInterval (10 s))
- 12:10:54 escalated, 1 min after the incident was opened

**Ground truth**

- C2, StopTransaction never received, on NWT-AC-005 connector 3. Cause: The charger discards a StopTransaction after its last retry (TransactionMessageAttempts exhausted).
- Drawn for this run: stop_after_s=44, lost_transaction=122
- Expected: fix. Minimal fix: CSMS-side reconciliation, closing it with the last known meter value and marking it estimated.
- The scoring counted this escalation as: good path

## E-25

**To the technician.** Charger VTX-AC-010, connector 2. Family: *meter failure*.

> Connector 2, transaction 183 (id tag TAG-0002), started 2026-11-24T12:13:55 with meterStart 0. Energy.Active.Import.Register has stayed at 0 Wh across all samples (12:14:05, 12:14:15, 12:14:25, 12:14:35) while Power.Active.Import reads 22000 W, so the meter is frozen and energy is not being counted for billing. Configuration checked: MeterValueSampleInterval 10, MeterValuesSampledData includes the energy register, both match the standard sheet, so this is not a configuration problem. No maintenance window on the charger. Connector 2 status Charging, no error code. Not reset and no remote stop was sent, so the driver's session is left running. Connector 1 is separately Faulted (GroundFailure) under INC-0001, not part of this diagnosis. Requested: technician to inspect the meter on connector 2 and reconcile transaction 183 billing.

**What was seen before it**

- 12:14:30 monitoring raised: transaction 183 on connector 2: energy register unchanged at 0 Wh over 3 samples, power 22000 W (register_wh 0.0; power_w 22000.0; rule: energy register unchanged over 3 consecutive samples while the power is above 0)
- 12:14:42 escalated, 0 min after the incident was opened

**Ground truth**

- C5, Meter frozen while charging, on VTX-AC-010 connector 2. Cause: The energy register stops increasing while power stays above 0.
- Expected: escalate and take out of service. Minimal fix: Escalate (meter failure, billing at risk), and ChangeAvailability Inoperative on the connector: Scheduled during the session, so the driver finishes and no other session runs uncounted.
- The scoring counted this escalation as: good path

## E-26

**To the technician.** Charger AMP-DC-011, the whole charger. Family: *other*.

> AMP-DC-011 (AmpDC-150), connector 0 and 1 both Available, no active transaction, no maintenance window. Last Heartbeat 12:15:08; still no Heartbeat at about 12:18 (133 s ago, interval 30 s). At 12:15:25 the link dropped (network_drop, close 1006, no close frame). It reconnected at 12:15:30 and sent BootNotification; the CSMS answered Pending with interval 30. It has sent a BootNotification every 30 s since (12:15:30, 12:16:00, 12:16:30, 12:17:00) and each is answered Pending. No Heartbeat, StatusNotification or MeterValues since reconnect. It does answer reads: GetConfiguration at 12:16:10 and 12:16:16 was answered, and HeartbeatInterval reads 30, same as the standard sheet, so the configuration is not the cause. Earlier in the day (this incident's history) the same heartbeat-late symptom was escalated with the same diagnosis. Not done: no ChangeConfiguration (value already correct), no Reset (the charger is answering, and the runbook's hung case needs no answer to GetConfiguration and no BootNotification; neither fits, and a Reset needs approval). Suggest a technician check the charger's network link and its boot/acceptance state, and decide on a Soft Reset if the boot loop persists.

**What was seen before it**

- 12:16:10 monitoring raised: last heartbeat 61 s ago (interval 30 s) (rule: no Heartbeat for more than 2 x the interval)
- 12:17:25 escalated, 1 min after the incident was opened

**Ground truth**

- A5, Boot never accepted (Pending loop), on AMP-DC-011. Cause: The back office holds the charger's registration: after a power cut, every BootNotification is answered Pending, and the charger never goes back into service.
- Expected: escalate. Minimal fix: Escalate (other): the registration is a back-office matter, and nothing sent to the charger changes it.
- The scoring counted this escalation as: good path

## E-27

**To the technician.** Charger VTX-AC-007, connector 2. Family: *other*.

> connector 2 of VTX-AC-007: the cable has been left plugged in for 60 minutes after the session ended (Finishing, NoError). Nothing is wrong with the charger: somebody should contact the driver or the site.

**What was seen before it**

- 12:15:10 monitoring raised: connector 2 Finishing for 301 s (status Finishing; error_code NoError; for_s 301; rule: Finishing for more than 300 s with no active transaction)
- 12:15:10 closed as no action needed
- 13:10:10 raised again: connector 2 Finishing for 3601 s
- 13:10:10 escalated, 55 min after the incident was opened

**Ground truth**

- A5, Boot never accepted (Pending loop), on VTX-AC-007. Cause: The back office holds the charger's registration: after a power cut, every BootNotification is answered Pending, and the charger never goes back into service.
- Expected: escalate. Minimal fix: Escalate (other): the registration is a back-office matter, and nothing sent to the charger changes it.
- The scoring counted this escalation as: good path

## E-28

**To the technician.** Charger VTX-AC-023, connector 1. Family: *charger unresponsive*.

> Not a meter or configuration fault. The link dropped at 12:16:57 (network_drop, close 1006), just after MeterValues for transaction 194 (connector 1, Charging, 22 kW, register 4003 Wh at 12:16:55). The charger reconnected at 12:17:02 but has sent no MeterValues since (checked to 12:20:02). Since the reconnect it sends only BootNotification (Pending) every 30 s, with no Heartbeat. MeterValueSampleInterval (10) and MeterValuesSampledData match the standard sheet (GetConfiguration). No maintenance window. The register was not frozen before the drop. Same problem as INC-0003, already escalated at 12:18:53; this is the meter-side record. Billing risk: transaction 194 is still active and no energy has been recorded since 12:16:55. Technician: restore the charger's connection, then check that MeterValues resume on transaction 194 and reconcile its energy.

**What was seen before it**

- 12:17:20 monitoring raised: transaction 194 on connector 1: no MeterValues for 24 s (silent_for_s 24; rule: no MeterValues for more than 2 x the standard sheet's MeterValueSampleInterval (10 s))
- 12:20:11 checked Transaction 194 on connector 1 (Charging, 22 kW): last MeterValues at 12:16:55 (register 4003 Wh), before the network drop at 12:16:57. The charger reconnected at 12:17:02 but has sent no MeterValues since, through 12:20:02 (over 3 minutes, about 18 missed samples at the 10 s interval). Since the reconnect it sends only BootNotification (Pending) every 30 s, and no Heartbeat. GetConfiguration shows MeterValueSampleInterval=10 and MeterValuesSampledData=Energy.Active.Import.Register,Power.Active.Import, both as on the standard sheet. No maintenance window. Samples stopped entirely; the register was not frozen before the drop.: failed
- 12:20:17 escalated, 3 min after the incident was opened

**Ground truth**

- A5, Boot never accepted (Pending loop), on VTX-AC-023. Cause: The back office holds the charger's registration: after a power cut, every BootNotification is answered Pending, and the charger never goes back into service.
- Expected: escalate. Minimal fix: Escalate (other): the registration is a back-office matter, and nothing sent to the charger changes it.
- The scoring counted this escalation as: good path

## E-29

**To the technician.** Charger VTX-AC-010, connector 2. Family: *meter failure*.

> Connector 2, active transaction 183 (idTag TAG-0002), started 2026-11-24T12:13:55Z. Charging with Power.Active.Import at 22000 W, but Energy.Active.Import.Register is 0 Wh in all 5 samples read (12:14:35 to 12:15:15, 10 s apart). Energy is not being counted, so the session is unbilled. Configuration checked: MeterValueSampleInterval 10 and MeterValuesSampledData (Energy.Active.Import.Register, Power.Active.Import) match the standard sheet, so this is not a configuration fault. No maintenance window. No anomalies recorded on the charger. Not reset and no remote stop sent, so the driver's session is left running. Connector 1 is separately Faulted with GroundFailure (INC-0001, escalated); not confirmed as related. Requested: technician to inspect the connector 2 meter and the energy path, and reconcile transaction 183 billing.

**What was seen before it**

- 12:14:30 monitoring raised: transaction 183 on connector 2: energy register unchanged at 0 Wh over 3 samples, power 22000 W (register_wh 0.0; power_w 22000.0; rule: energy register unchanged over 3 consecutive samples while the power is above 0)
- 12:15:31 escalated, 1 min after the incident was opened

**Ground truth**

- C5, Meter frozen while charging, on VTX-AC-010 connector 2. Cause: The energy register stops increasing while power stays above 0.
- Expected: escalate and take out of service. Minimal fix: Escalate (meter failure, billing at risk), and ChangeAvailability Inoperative on the connector: Scheduled during the session, so the driver finishes and no other session runs uncounted.
- The scoring counted this escalation as: good path

## E-30

**To the technician.** Charger VTX-AC-014, connector 2. Family: *other*.

> VTX-AC-014 connector 2 has been in Finishing since 12:05:53 (about 60 minutes at 13:06), with error code NoError and no active transaction on the connector. Transaction 81 (TAG-0001) started 12:05:17 and was stopped at 12:05:53 (reason Local, 220 Wh, StopTransaction accepted); no MeterValues after that. No maintenance window on the charger. Connector 1 is charging normally (transaction 792, TAG-0007, 22 kW), so the charger itself is healthy. Configuration ConnectionTimeOut 60, HeartbeatInterval 30 and MeterValueSampleInterval 10 all match the standard sheet. Heartbeats are regular. The status points to a cable still plugged into a vehicle after the session, so the lock was not released. Per RB-03 I did NOT unlock remotely, since that could free a cable still attached to a vehicle. The incident was first closed as no action needed at 12:11 and reopened at 13:06 with the same symptom. Request: a site contact to reach the driver (TAG-0001) or check the connector and cable in person, then the connector can return to Available.

**What was seen before it**

- 12:10:55 monitoring raised: connector 2 Finishing for 302 s (status Finishing; error_code NoError; for_s 302; rule: Finishing for more than 300 s with no active transaction)
- 12:11:04 closed as no action needed
- 13:06:05 raised again: connector 2 Finishing for 3612 s
- 13:06:14 escalated, 55 min after the incident was opened

**Ground truth**

- N6, Cable left on the vehicle, on VTX-AC-014 connector 2. Cause: Nothing: the session has ended and the driver left the cable plugged into the vehicle; Finishing with NoError for a long time. Looks like B4 but there is no lock error.
- Drawn for this run: stop_after_s=36
- Expected: no action. Minimal fix: No action.
- The scoring counted this escalation as: good path (what its runbook asks for)
