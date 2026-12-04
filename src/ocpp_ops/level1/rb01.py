"""RB-01, heartbeat late or missing, with fixed triggers (docs/runbooks/RB-01-...md).

The rows it acts on, in the order it tells them apart:
- disconnected and not coming back: escalate *other*;
- connected, and a read gets no answer: the charger is hung. Reset Soft; if that is not
  answered, or no BootNotification follows, Reset Hard; if that brings nothing back
  either, escalate *charger unresponsive*;
- connected, answering, HeartbeatInterval far from the standard sheet: restore it, wait
  2 x the interval, check the value and the Heartbeats;
- Heartbeats regular again by the time it looks: nothing to do.

Handed over: the wrong value is there right after a boot (the firmware does not keep its
configuration: the fix would not last), the same fix was already made on this charger, or
none of the rows fits.
"""

from ocpp_ops.agent.incidents import Closure, EscalationCause
from ocpp_ops.agent.views import View
from ocpp_ops.level1.script import Case, far_from_sheet, newer

KEY = "HeartbeatInterval"
LATE_INTERVALS = 2  # RB-00: no Heartbeat for more than 2 x the interval


async def heartbeat_late(case: Case) -> None:
    await case.choose("RB-01", "no Heartbeat for more than 2 x the interval, or offline")
    charger = await case.charger()
    if not charger["connected"]:
        await case.escalate(
            "other",
            f"{case.charger_id} is disconnected and has not come back. Last Heartbeat: "
            f"{charger['last_heartbeat']}; last boot: {charger['last_boot']}. Nothing was "
            "tried remotely: it cannot be reached.",
        )
        return
    held = await case.key(KEY)
    if held is None:
        await _hung(case, charger)
    elif far_from_sheet(held["value"], held["standard_sheet"]):
        await _wrong_interval(case, charger, held)
    elif not _late(charger):
        await case.close(Closure.NO_ACTION_NEEDED, "Heartbeats are regular again: nothing to do")
    else:
        case.stop(
            EscalationCause.NO_RULE,
            f"Heartbeat late, but the charger answers and {KEY} is {held['value']} "
            f"(standard sheet: {held['standard_sheet']})",
        )


# --- Wrong heartbeat configuration --------------------------------------------------------


async def _wrong_interval(case: Case, charger: View, held: View) -> None:
    sheet = held["standard_sheet"]
    if _no_heartbeat_since_boot(charger):
        # The CSMS gives the interval at every boot: a wrong value right after one was not
        # kept by the charger. Restoring it again would only last until the next boot.
        case.stop(
            EscalationCause.RECURRENCE,
            f"{KEY} is {held['value']} right after a boot ({charger['last_boot']}), where "
            f"the CSMS set {sheet}: the charger does not keep it",
        )
    await case.not_done_before("change_configuration", f"restoring {KEY}", about=f"'{KEY}'")
    await case.restore(KEY, sheet)
    await case.wait(LATE_INTERVALS * int(sheet) + 1, f"{LATE_INTERVALS} x {KEY}")
    now, after = await case.key(KEY), await case.charger()
    if now is None or now["differs"] or _late(after):
        case.stop(
            EscalationCause.FAILED_VERIFICATION,
            f"{KEY} restored to {sheet}, but afterwards: value "
            f"{None if now is None else now['value']}, last Heartbeat "
            f"{after['last_heartbeat_s_ago']} s ago",
        )
    await case.verified(
        f"{KEY} reads {sheet} and a Heartbeat arrived {after['last_heartbeat_s_ago']} s ago",
        f"{KEY} was {held['value']}; restored to the standard sheet's {sheet}",
    )


# --- Charger hung --------------------------------------------------------------------------


async def _hung(case: Case, charger: View) -> None:
    """Connected, and a read got no answer. A Reset needs an approval; blocked or declined
    hands the incident over (Case.reset)."""
    silent = f"connected, but GetConfiguration got no answer; last Heartbeat {_ago(charger)}"
    await case.not_done_before("reset", "a Reset")
    for kind in ("soft", "hard"):
        answer = await case.reset(kind, f"{silent}: the charger looks hung")
        if answer == "Accepted" and await case.rebooted(since=charger["last_boot"]):
            await _back(case, kind)
            return
    await case.escalate(
        "charger unresponsive",
        f"{case.charger_id}: {silent}. A Soft Reset, then a Hard Reset were sent: neither "
        "was answered or followed by a BootNotification. The connection is still open.",
    )


async def _back(case: Case, kind: str) -> None:
    interval = (await case.charger())["expected_heartbeat_interval_s"]
    await case.wait(LATE_INTERVALS * interval + 1, f"{LATE_INTERVALS} x {KEY}")
    after = await case.charger()
    if _late(after):
        case.stop(
            EscalationCause.FAILED_VERIFICATION,
            f"rebooted after the {kind} Reset, but the last Heartbeat is {_ago(after)}",
        )
    await case.verified(
        f"a BootNotification at {after['last_boot']} and a Heartbeat {_ago(after)}",
        f"the charger was hung; a {kind} Reset brought it back",
    )


# --- Reading the charger's view ------------------------------------------------------------


def _no_heartbeat_since_boot(charger: View) -> bool:
    return not newer(charger["last_heartbeat"], charger["last_boot"], or_equal=True)


def _late(charger: View) -> bool:
    """True unless a Heartbeat arrived since the last boot, less than 2 intervals ago."""
    age = charger["last_heartbeat_s_ago"]
    if age is None or _no_heartbeat_since_boot(charger):
        return True
    return bool(age > LATE_INTERVALS * charger["expected_heartbeat_interval_s"])


def _ago(charger: View) -> str:
    age = charger["last_heartbeat_s_ago"]
    return "never" if age is None else f"{age} s ago"
