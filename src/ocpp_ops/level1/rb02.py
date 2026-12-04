"""RB-02, connector Faulted, with fixed triggers (docs/runbooks/RB-02-connector-faulted.md).

In the order it tells the cases apart:
- at least 2 Faulted episodes in 30 minutes, each followed by Available: intermittent
  hardware. Escalate *intermittent connector failure* with the pattern. No Reset;
- a safety-related or a temperature code: never a Reset. Watch the connector for up to 10
  minutes. Flapping meanwhile: intermittent, as above. Faulted all along: escalate
  *connector hardware failure*. A temperature code back to Available once: strong heat,
  nothing to do;
- a software or transient code, first time: Reset Soft once no session runs on the
  charger; Faulted again after the reboot: Reset Hard; still Faulted: escalate *connector
  hardware failure*.

Handed over: a code it does not know, a safety code that went away once (the pattern is
not clear yet), a connector already reset for this.
"""

from datetime import datetime

from ocpp_ops.agent.incidents import Closure, EscalationCause
from ocpp_ops.level1.script import LOOK_EVERY_S, Case

SAFETY = frozenset(
    {"GroundFailure", "OverCurrentFailure", "OverVoltage", "UnderVoltage", "PowerSwitchFailure"}
)
TEMPERATURE = frozenset({"HighTemperature"})
SOFTWARE = frozenset(
    {"ConnectorLockFailure", "ReaderFailure", "EVCommunicationError", "InternalError", "OtherError"}
)
FLAPPING_EPISODES, HISTORY_MINUTES = 2, 30  # RB-00: 2 Faulted episodes within 30 minutes
WATCH_S = 600  # "watch the connector for up to 10 minutes"
STAYS_AVAILABLE_S = 180  # after a Reset: "stays Available (watch at least a few minutes)"

Episode = dict[str, str | None]  # "code", "from", "until" (None: still Faulted), "then"


async def connector_faulted(case: Case) -> None:
    await case.choose("RB-02", "a connector reports Faulted with an error code")
    episodes = await _episodes(case)
    if not episodes:
        case.stop(EscalationCause.NO_RULE, "no Faulted status in the last 30 minutes")
    code = episodes[-1]["code"]
    if _flapping(episodes):
        await _intermittent(case, episodes)
    elif code in SAFETY | TEMPERATURE:
        await _watch(case, str(code))
    elif code in SOFTWARE:
        await _restart(case, str(code))
    else:
        case.stop(
            EscalationCause.NO_RULE, f"Faulted with a code the runbook does not class: {code}"
        )


# --- The connector's history ---------------------------------------------------------------


async def _episodes(case: Case) -> list[Episode]:
    """The Faulted episodes of the connector in the last 30 minutes, oldest first. A boot
    that reports Faulted again is the same episode."""
    episodes: list[Episode] = []
    faulted = False
    for status in await case.statuses(HISTORY_MINUTES):
        if status["status"] == "Faulted" and not faulted:
            episodes.append(
                {"code": status["error_code"], "from": status["at"], "until": None, "then": None}
            )
        elif status["status"] != "Faulted" and faulted:
            episodes[-1] |= {"until": status["at"], "then": status["status"]}
        faulted = status["status"] == "Faulted"
    return episodes


def _flapping(episodes: list[Episode]) -> bool:
    return sum(episode["then"] == "Available" for episode in episodes) >= FLAPPING_EPISODES


def _pattern(episodes: list[Episode]) -> str:
    """Count, durations, time between and error code: what a technician is told."""
    over = [e for e in episodes if e["until"] is not None]
    lasted = [f"{_seconds(e['from'], e['until']):.0f} s" for e in over]
    between = [
        f"{_seconds(earlier['until'], later['from']):.0f} s"
        for earlier, later in zip(over, episodes[1:], strict=False)
    ]
    codes = ", ".join(sorted({str(e["code"]) for e in episodes}))
    return (
        f"{len(episodes)} Faulted episodes in the last {HISTORY_MINUTES} minutes ({codes}), "
        f"lasting {', '.join(lasted)}, with {', '.join(between) or 'no time'} between them"
    )


def _seconds(start: str | None, end: str | None) -> float:
    assert start is not None and end is not None
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


# --- The cases ------------------------------------------------------------------------------


async def _intermittent(case: Case, episodes: list[Episode]) -> None:
    await case.escalate(
        "intermittent connector failure",
        f"{_where(case)} goes Faulted and comes back by itself: {_pattern(episodes)}. "
        "No Reset and no availability change were made.",
    )


async def _watch(case: Case, code: str) -> None:
    """A safety-related or temperature code: no Reset. Look for up to 10 minutes."""
    episodes: list[Episode] = []
    for _ in range(WATCH_S // LOOK_EVERY_S):
        await case.wait(LOOK_EVERY_S, f"watching the connector ({code}): no Reset on this code")
        episodes = await _episodes(case)
        if _flapping(episodes):
            await _intermittent(case, episodes)
            return
    if len(episodes) == 1 and episodes[0]["until"] is None:
        what = "overheating" if code in TEMPERATURE else "a safety-related code"
        await case.escalate(
            "connector hardware failure",
            f"{_where(case)} has been Faulted with {code} since {episodes[0]['from']} "
            f"({what}) and stayed Faulted through {WATCH_S // 60} minutes of watching. No "
            "Reset was sent: a restart must not be tried on this code.",
        )
    elif code in TEMPERATURE and (await case.connector())["status"] == "Available":
        await case.close(
            Closure.NO_ACTION_NEEDED,
            f"{code} once, back to Available by itself: the charger protected itself",
        )
    else:
        case.stop(
            EscalationCause.NO_RULE,
            f"{code}: Faulted, then back by itself once; not a clear pattern after "
            f"{WATCH_S // 60} minutes: {_pattern(episodes)}",
        )


async def _restart(case: Case, code: str) -> None:
    """A software or transient code, first time: Soft, then Hard, then a technician."""
    await case.not_done_before("reset", "a Reset")
    since = (await case.charger())["last_boot"]
    for kind in ("soft", "hard"):
        reason = f"{_where(case)} Faulted with {code}, a code a restart often clears"
        answer = await case.reset(kind, reason)
        if answer == "Accepted" and await case.rebooted(since) and await _stays_available(case):
            await case.verified(
                f"Available with NoError after the reboot, and still {STAYS_AVAILABLE_S} s later",
                f"{code} cleared by a {kind} Reset",
            )
            return
        since = (await case.charger())["last_boot"]
    await case.escalate(
        "connector hardware failure",
        f"{_where(case)} is Faulted with {code}. A Soft Reset, then a Hard Reset were "
        "tried: it is Faulted again after each. A restart does not clear it.",
    )


async def _stays_available(case: Case) -> bool:
    for _ in range(STAYS_AVAILABLE_S // LOOK_EVERY_S + 1):
        connector = await case.connector()
        if (connector["status"], connector["error_code"]) != ("Available", "NoError"):
            return False
        await case.wait(LOOK_EVERY_S, "does it stay Available?")
    return True


def _where(case: Case) -> str:
    connector = case.incident.connector_id
    if connector in (None, 0):
        return f"{case.charger_id} (the whole charger)"
    return f"connector {connector} of {case.charger_id}"
