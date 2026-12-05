"""RB-04, connector Unavailable, with fixed triggers
(docs/runbooks/RB-04-connector-unavailable.md).

It all turns on the maintenance schedule:
- a window covers the connector and is still running: planned work. Nothing to do; look
  again once it has ended;
- its window ended, and more than the "left out of service" delay ago: ask for the approval
  to put it back in service (ChangeAvailability Operative), then check it is back;
- its window ended less than that delay ago: not yet; look again then.

Handed over: Unavailable with no window at all (somebody may have taken it out of service
on purpose), with an error code (that is RB-02's), or already put back once for this.
"""

from ocpp_ops.agent.incidents import Closure, EscalationCause
from ocpp_ops.agent.views import View
from ocpp_ops.level1.script import LOOK_EVERY_S, Case

BACK_WITHIN_S = 120  # after the change: the new status follows shortly


async def connector_unavailable(case: Case) -> None:
    await case.choose("RB-04", "a connector, or the whole charger, reports Unavailable")
    connector = await case.connector()
    if connector["status"] != "Unavailable":
        await case.close(Closure.NO_ACTION_NEEDED, f"back by itself: {connector['status']}")
        return
    if connector["error_code"] != "NoError":
        case.stop(
            EscalationCause.NO_RULE,
            f"Unavailable with {connector['error_code']}: an error code is another runbook's",
        )
    windows = await case.windows()
    running = [window for window in windows if window["state"] == "running"]
    ended = [window for window in windows if window["state"] == "ended"]
    left_after = case.thresholds.unavailable_after_window_s
    if running:
        ends_in = max(window["ends_in_s"] for window in running)
        await _later(case, ends_in + left_after, "inside a maintenance window: planned work")
    elif not ended:
        case.stop(
            EscalationCause.NO_RULE,
            "Unavailable with no maintenance window: it may have been taken out of service "
            "on purpose",
        )
    elif (since := min(window["ended_s_ago"] for window in ended)) <= left_after:
        await _later(case, left_after - since, f"its maintenance window ended {since} s ago")
    else:
        await _put_back(case, connector, since)


async def _later(case: Case, seconds: float, why: str) -> None:
    """Nothing to do now. Look again when it could have become a forgotten connector."""
    again = int(seconds) // 60 + 1
    await case.close(Closure.NO_ACTION_NEEDED, why, check_again_in_minutes=again)


async def _put_back(case: Case, connector: View, since: int) -> None:
    await case.not_done_before("change_availability", "putting it back in service")
    reason = (
        f"Unavailable (NoError) for {connector['in_this_status_for_s']} s; its maintenance "
        f"window ended {since} s ago: left out of service after the work"
    )
    answer = await case.set_availability(True, reason)
    if answer != "Accepted":
        case.stop(EscalationCause.FAILED_VERIFICATION, f"ChangeAvailability answered {answer}")
    for _ in range(BACK_WITHIN_S // LOOK_EVERY_S):
        await case.wait(LOOK_EVERY_S, "the new status follows")
        status = (await case.connector())["status"]
        if status != "Unavailable":
            await case.verified(
                f"the connector reports {status}", "put back in service after its maintenance"
            )
            return
    case.stop(EscalationCause.FAILED_VERIFICATION, "set Operative, still Unavailable")
