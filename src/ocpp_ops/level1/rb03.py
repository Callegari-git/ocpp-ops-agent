"""RB-03, connector stuck in Preparing or Finishing, with fixed triggers
(docs/runbooks/RB-03-connector-stuck.md).

- Preparing far too long, ConnectionTimeOut far from the standard sheet: restore it, wait
  2 x the timeout, check the value and that the connector left Preparing;
- Finishing with the error code ConnectorLockFailure: the lock did not release.
  UnlockConnector; if the answer is UnlockFailed, Reset Soft once no session runs on the
  charger (a Reset blocked by a session is waited for, never a reason to escalate); still
  in Finishing after the reboot: escalate *connector hardware failure*. NotSupported:
  escalate *other*;
- Finishing with NoError: the cable was left on the vehicle. No remote action; look again
  when it has lasted an hour, and then escalate *other*.

Handed over: Preparing with a ConnectionTimeOut as on the sheet, a transaction still on
the connector, another error code, a connector already unlocked or fixed for this.
"""

from ocpp_ops.agent.incidents import Closure, EscalationCause
from ocpp_ops.agent.views import View
from ocpp_ops.level1.script import LOOK_EVERY_S, Case, far_from_sheet

KEY = "ConnectionTimeOut"
LEAVES_WITHIN_TIMEOUTS = 2  # "wait up to 2 x ConnectionTimeOut"
AVAILABLE_WITHIN_S = 180  # after an unlock: "Available within a few minutes"
LEFT_FOR_S = 3600  # a cable left for more than one hour is escalated


async def connector_stuck(case: Case) -> None:
    await case.choose("RB-03", "a connector stays in Preparing or Finishing")
    connector = await case.connector()
    if connector["status"] == "Preparing":
        await _preparing(case)
    elif connector["status"] == "Finishing":
        await _finishing(case, connector)
    else:
        await case.close(
            Closure.NO_ACTION_NEEDED, f"no longer stuck: the connector is {connector['status']}"
        )


# --- Preparing ------------------------------------------------------------------------------


async def _preparing(case: Case) -> None:
    held = await case.key(KEY)
    if held is None:
        case.stop(EscalationCause.NO_RULE, f"stuck in Preparing, and {KEY} could not be read")
    sheet = held["standard_sheet"]
    if not far_from_sheet(held["value"], sheet):
        case.stop(
            EscalationCause.NO_RULE,
            f"Preparing far too long with {KEY} at {held['value']} (standard sheet: {sheet})",
        )
    await case.not_done_before("change_configuration", f"restoring {KEY}", about=f"'{KEY}'")
    await case.restore(KEY, sheet)
    await case.wait(LEAVES_WITHIN_TIMEOUTS * int(sheet) + 1, f"{LEAVES_WITHIN_TIMEOUTS} x {KEY}")
    now, after = await case.key(KEY), await case.connector()
    if now is None or now["differs"] or after["status"] == "Preparing":
        case.stop(
            EscalationCause.FAILED_VERIFICATION,
            f"{KEY} restored to {sheet}, but afterwards: value "
            f"{None if now is None else now['value']}, connector {after['status']}",
        )
    await case.verified(
        f"{KEY} reads {sheet} and the connector left Preparing (now {after['status']})",
        f"{KEY} was {held['value']}; restored to the standard sheet's {sheet}",
    )


# --- Finishing ------------------------------------------------------------------------------


async def _finishing(case: Case, connector: View) -> None:
    charger = await case.charger()
    here = [t for t in charger["active_transactions"] if t["connector"] == connector["connector"]]
    if here:
        case.stop(
            EscalationCause.NO_RULE,
            f"Finishing, with transaction {here[0]['transaction']} still active on it",
        )
    if connector["error_code"] == "ConnectorLockFailure":
        await _lock(case)
    elif connector["error_code"] == "NoError":
        await _cable_left(case, connector)
    else:
        case.stop(EscalationCause.NO_RULE, f"Finishing with {connector['error_code']}")


async def _lock(case: Case) -> None:
    """The lock did not release: the driver cannot take the cable out."""
    await case.not_done_before("unlock_connector", "an unlock")
    where = f"connector {case.incident.connector_id} of {case.charger_id}"
    answer = await case.unlock("Finishing with ConnectorLockFailure: the lock did not release")
    if answer == "Unlocked":
        await _released(case, "an unlock", "the lock released on UnlockConnector")
    elif answer == "UnlockFailed":
        since = (await case.charger())["last_boot"]
        reset = await case.reset("soft", "UnlockFailed: at power-up the charger tries its locks")
        if reset != "Accepted" or not await case.rebooted(since):
            case.stop(EscalationCause.FAILED_VERIFICATION, f"Soft Reset: {reset}, no reboot seen")
        if (await case.connector())["status"] == "Finishing":
            await case.escalate(
                "connector hardware failure",
                f"{where}: the lock is jammed. Finishing with ConnectorLockFailure; "
                "UnlockConnector answered UnlockFailed; still in Finishing after a Soft "
                "Reset. The cable cannot be taken out.",
            )
        else:
            await _released(case, "a Soft Reset", "the lock released at power-up")
    elif answer == "NotSupported":
        await case.escalate(
            "other", f"{where}: Finishing with ConnectorLockFailure, and UnlockConnector "
            "is answered NotSupported: it cannot be unlocked remotely.",
        )  # fmt: skip
    else:
        case.stop(EscalationCause.FAILED_VERIFICATION, f"UnlockConnector answered {answer}")


async def _released(case: Case, after: str, summary: str) -> None:
    """The connector must go Available within a few minutes (the driver takes the cable)."""
    for _ in range(AVAILABLE_WITHIN_S // LOOK_EVERY_S):
        await case.wait(LOOK_EVERY_S, "the driver takes the cable out")
        if (await case.connector())["status"] == "Available":
            await case.verified(f"the connector went Available after {after}", summary)
            return
    status = (await case.connector())["status"]
    case.stop(EscalationCause.FAILED_VERIFICATION, f"after {after}, still {status}")


async def _cable_left(case: Case, connector: View) -> None:
    """Finishing with NoError: the lock is free, the cable is still on a vehicle. Unlocking
    would free a cable that is attached to a car: no remote action."""
    left_for = connector["in_this_status_for_s"]
    if left_for > LEFT_FOR_S:
        await case.escalate(
            "other",
            f"connector {connector['connector']} of {case.charger_id}: the cable has been "
            f"left plugged in for {left_for // 60} minutes after the session ended "
            "(Finishing, NoError). Nothing is wrong with the charger: somebody should "
            "contact the driver or the site.",
        )
        return
    again = (LEFT_FOR_S - left_for) // 60 + 1
    await case.close(
        Closure.NO_ACTION_NEEDED,
        f"the cable was left on the vehicle ({left_for} s in Finishing, NoError)",
        check_again_in_minutes=again,
    )
