# RB-01 Heartbeat late or missing

## Triggers

- No Heartbeat from a charger for more than 2 × the standard sheet's HeartbeatInterval.
- A charger that stopped sending anything at all.

## Checks

1. **Connection:** is the charger connected? Look for DISCONNECTED / CONNECTED lines in its
   message log.
2. **Other traffic:** since the last Heartbeat, does the charger still send other messages
   (StatusNotification, MeterValues, StartTransaction...)?
3. **Commands:** does the charger answer a read? Send GetConfiguration for HeartbeatInterval.
4. **Configuration:** compare HeartbeatInterval with the standard sheet.
5. **Boot history:** when was the last BootNotification? Were Heartbeats regular after it,
   and when did they stop? Has this charger needed the same fix before (incident history)?

## Tell the cases apart

| What you see | What it means |
|--------------|---------------|
| Disconnected, then reconnected once, queued messages delivered | Short network outage. Normal: close as *no action needed* |
| Disconnected and not coming back, or reconnecting again and again | Connection problem on the charger's side: escalate *other* with the reconnect pattern |
| Connected, other messages arrive, HeartbeatInterval differs from the sheet | Wrong heartbeat configuration |
| Same as above, and the wrong value came back after a boot (or this charger already needed this fix) | The firmware does not keep its configuration |
| Connected, nothing arrives, GetConfiguration gets no answer | The charger is hung: connection open, nobody home |

## Actions

**Wrong heartbeat configuration**
1. ChangeConfiguration HeartbeatInterval to the standard sheet's value.

**Firmware does not keep its configuration**
1. ChangeConfiguration HeartbeatInterval to the standard sheet's value (it restores
   monitoring until the next boot).
2. Escalate *firmware does not keep configuration*: say which value comes back, and that
   it comes back after boot. Do not Reset again: a Reset brings the wrong value back.

**Charger hung**
1. Reset Soft (human approval; blocked if a transaction is active).
2. If the Soft Reset is not answered, or no BootNotification follows within a few
   minutes, Reset Hard (human approval; same block).
3. If the Hard Reset does not bring the charger back either, escalate *charger
   unresponsive*, saying that both resets were tried. No further Reset.

## Verify

- Configuration: GetConfiguration shows the sheet's value **and** Heartbeats arrive at that
  interval (wait 2 × the interval).
- Hung charger: a new BootNotification and regular Heartbeats after the Soft or the Hard
  Reset.

## Close

*Resolved* when Heartbeats are regular again; *escalated* for firmware or unresponsive
chargers; *no action needed* for a single short outage.
