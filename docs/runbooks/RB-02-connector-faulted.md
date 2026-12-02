# RB-02 Connector Faulted

## Triggers

- StatusNotification Faulted with an error code, on a connector or on connector 0 (the
  whole charger).

## Checks

1. **Error code** and vendor error code / info, if any.
2. **History of this connector:** how many times did it go Faulted, then Available, in the
   last 30 minutes? How long did each Faulted episode last?
3. **Active transactions** on the charger (other connectors included).
4. **Incident history:** was this connector already reset or escalated for this?

## Tell the cases apart

Classify the error code first:

- **Safety-related:** GroundFailure, OverCurrentFailure, OverVoltage, UnderVoltage,
  PowerSwitchFailure. A remote restart must not be tried on these.
- **Temperature:** HighTemperature. Either the weather (strong heat: the charger protects
  itself and comes back once it has cooled down) or the charger overheating because of a
  hardware problem (fan, ventilation). A restart does not cool anything down.
- **Software or transient:** ConnectorLockFailure, ReaderFailure, EVCommunicationError,
  InternalError, OtherError. A restart often clears them.

Then look at the history:

| What you see | What it means |
|--------------|---------------|
| Faulted / Available / Faulted... at least twice in 30 minutes | Intermittent hardware. Do not treat a single Available as fixed |
| Safety-related code, Faulted and staying Faulted | Hardware failure |
| Software or transient code, first time | Probably a software state a restart clears |
| Software or transient code, still Faulted after a Soft and a Hard Reset | Hardware failure after all |
| HighTemperature, back to Available by itself, once | Strong heat: the charger protected itself. Normal |
| HighTemperature, staying Faulted, or coming back again and again | Overheating hardware |

If a safety-related or temperature code just appeared and there is no history yet,
**watch the connector for up to 10 minutes** before escalating: if it goes back to Available by itself, it is
intermittent; keep watching until the pattern is clear.

## Actions

**Intermittent hardware**
1. Escalate *intermittent connector failure* with the pattern: number of Faulted episodes,
   their duration, the time between them, the error code. No Reset, no availability change.

**Hardware failure**
1. Escalate *connector hardware failure* with the error code and how long it has lasted.
   Never set the connector Operative, never Reset for a safety-related code.

**Software or transient, first time**
1. Check there is no active transaction on the charger.
2. Reset Soft (human approval).
3. If the connector is Faulted again after the reboot, Reset Hard (human approval, same
   check).
4. If it is still Faulted, escalate *connector hardware failure*, saying that both resets
   were tried. No further Reset.

**Temperature**
1. No Reset. Watch the connector (up to 10 minutes).
2. Back to Available by itself, once: close as *no action needed*, noting the episode.
3. Staying Faulted: escalate *connector hardware failure* (overheating).
   Coming back again and again: escalate *intermittent connector failure* with the
   pattern.

## Verify

- After a Reset: the connector reports Available with NoError after the reboot, and stays
  Available (watch at least a few minutes).
- After an escalation: nothing to verify on the charger; the escalation is recorded.

## Close

*Resolved* only after the connector stayed Available; *escalated* otherwise. Never close
as resolved on a single Available if the connector has a history of flapping.
