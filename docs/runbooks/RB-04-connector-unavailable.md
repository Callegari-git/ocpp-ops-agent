# RB-04 Connector Unavailable

## Triggers

- A connector reports Unavailable, or connector 0 reports Unavailable (the whole charger).

If the error code is not NoError, use [RB-02](RB-02-connector-faulted.md) instead.

## Checks

1. **Since when** the connector has been Unavailable (status duration; it survives reboots).
2. **Maintenance schedule:** is there a window for this charger or connector? Has it ended?
   Compare its end with now.
3. **Incident history:** was the availability already changed for this connector?
4. **Reboots around the window:** a BootNotification near the end of the window is a good
   sign that the work is finished: technicians often restart the charger themselves.

## Tell the cases apart

| What you see | What it means |
|--------------|---------------|
| A maintenance window covers it and is still running | Planned work. Normal: close as *no action needed* |
| The window ended more than 10 minutes ago, still Unavailable | Left out of service after the work |
| No window at all, Unavailable for a long time | Unknown reason: somebody may have taken it out of service on purpose (vandalism, a complaint, a safety concern) |

## Actions

**Left out of service after the work**
1. Ask for human approval before ChangeAvailability Operative on that connector (or
   connector 0 for the whole charger): the approval stands for the technician's go. Say
   when the window ended and whether the charger rebooted near its end.
   Blocked while a maintenance window runs: check again just before sending.
   A Reset does not fix this: the availability is kept across reboots.

**No window, unknown reason**
1. Ask for human approval before ChangeAvailability Operative, and say that no maintenance
   window explains it: the connector may have been taken out of service on purpose.

## Verify

- The connector reports Available (or the status it had before, e.g. Preparing if a
  driver is waiting).

## Close

*Resolved* when the connector is back in service; *no action needed* during a running
window. Never set a connector Operative during its maintenance window.
