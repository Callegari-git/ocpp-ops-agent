"""The level-1 script: it works incidents by the operator runbooks, with fixed triggers.

Three levels work incidents: this script, then the agent, then a human. The script uses
the same tools as the agent (agent/operations.py, under the actor "script"), so the same
bounded reads, guardrails, approvals and incident log apply to it.

It acts on a clear case only: one row of the runbook's "Tell the cases apart" table,
decided by values it has read. Then it follows that row's actions, each next step taken on
an explicit answer or status, as the runbook writes them. Everywhere else it hands the
incident over, with what it saw and did on record for whoever takes it:

- no rule: the symptom, or what the checks show, fits no row it knows;
- failed verification: an action did not do what its row expects (an unexpected answer,
  an approval declined, a guardrail's block, a check that fails afterwards);
- recurrence: the fix it is about to make was already made for this (it did not last),
  or the incident is back after it was escalated or handed over;
- ambiguity: another incident, with another symptom, is open on the same charger.

Written from the runbooks only (docs/runbooks/), never from the simulator's fault catalog:
this package imports nothing of ocpp_ops.faults or ocpp_ops.eval (a test checks it).
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NoReturn

from ocpp_ops.agent.incidents import (
    Closure,
    EscalationCause,
    Event,
    Incident,
    IncidentLog,
    Status,
    Symptom,
)
from ocpp_ops.agent.operations import MAX_WAIT_S, Operations
from ocpp_ops.agent.thresholds import Thresholds
from ocpp_ops.agent.views import MAX_MESSAGES, View
from ocpp_ops.clock import Clock

ACTOR = "script"
# After a Reset the charger answered: how long a BootNotification may take, looked for
# this often. Just over the 180 s after which the guardrails call a Soft Reset "without
# effect" and let a Hard Reset through.
REBOOT_WITHIN_S, LOOK_EVERY_S = 210, 30
# A connector in one of these has a session (OCPP 1.6 §4.9): a Reset is blocked meanwhile.
IN_SESSION = frozenset({"Charging", "SuspendedEV", "SuspendedEVSE"})
SESSIONS_END_WITHIN_S, LOOK_AGAIN_S = 900, 60


class HandOver(Exception):
    """The script stops here: the incident goes to the next level, with why."""

    def __init__(self, cause: EscalationCause, summary: str) -> None:
        super().__init__(summary)
        self.cause = cause
        self.summary = summary


@dataclass
class Case:
    """One incident in the script's hands, and the few moves every runbook makes with the
    tools. Each move that fails to do what the runbook expects hands the incident over."""

    ops: Operations
    incident: Incident
    # The thresholds in force, as whoever works an incident is told them.
    thresholds: Thresholds
    now: Clock

    @property
    def id(self) -> str:
        return self.incident.id

    @property
    def charger_id(self) -> str:
        return self.incident.charger_id

    def stop(self, cause: EscalationCause, summary: str) -> NoReturn:
        raise HandOver(cause, summary)

    # --- Reads ---

    async def charger(self) -> View:
        return await self.ops.get_charger(self.id, self.charger_id)

    async def key(self, key: str) -> View | None:
        """One configuration key as the charger holds it now, next to the standard sheet
        ("value", "standard_sheet", "differs"). None: the charger did not answer the read.
        A charger that could not be asked, or does not know the key, is not a clear case."""
        view = await self.ops.get_configuration(self.id, self.charger_id, [key])
        if view.get("outcome") == "no_answer":
            return None
        held = [entry for entry in view.get("keys", []) if entry["key"] == key]
        if len(held) != 1 or held[0]["standard_sheet"] is None:
            self.stop(EscalationCause.NO_RULE, f"could not read {key}: {view}")
        return held[0]

    async def connector(self) -> View:
        """The incident's connector as the CSMS sees it now: "status", "error_code",
        "in_this_status_for_s"."""
        wanted = self.incident.connector_id or 0
        found = [c for c in (await self.charger())["connectors"] if c["connector"] == wanted]
        if not found:
            self.stop(EscalationCause.NO_RULE, f"connector {wanted} has reported no status")
        return found[0]

    async def statuses(self, last_minutes: float) -> list[View]:
        """The StatusNotifications of the incident's connector, oldest first: "at",
        "status", "error_code"."""
        view = await self.ops.get_messages(
            self.id,
            self.charger_id,
            connector_id=self.incident.connector_id or 0,
            types=["StatusNotification"],
            last_minutes=last_minutes,
            limit=MAX_MESSAGES,
        )
        return [
            {
                "at": line["at"],
                "status": line["payload"]["status"],
                "error_code": line["payload"].get("errorCode"),
            }
            for line in view["messages"]
            if line["type"] == "CALL"
        ]

    async def transactions(self) -> list[View]:
        """The active transactions on the incident's connector, oldest first, each with
        its last meter samples."""
        view = await self.ops.get_transactions(self.id, self.charger_id, self.incident.connector_id)
        return sorted(view.get("active", []), key=lambda one: str(one["started_at"]))

    async def windows(self) -> list[View]:
        """The maintenance windows that cover the incident's connector (its own, or the
        whole charger's), oldest first, each with where it stands now ("state")."""
        view = await self.ops.get_maintenance_schedule(self.id, self.charger_id)
        mine = ("whole charger", self.incident.connector_id)
        return [window for window in view["windows"] if window["connector"] in mine]

    async def events(self, kind: str, last_minutes: float) -> list[View]:
        """Lines of one kind (CONNECTED, DISCONNECTED...) of the charger's message log."""
        view = await self.ops.get_messages(
            self.id, self.charger_id, types=[kind], last_minutes=last_minutes, limit=MAX_MESSAGES
        )
        return list(view["messages"])

    async def history(self) -> list[View]:
        """The charger's incidents, this one included, oldest first."""
        view = await self.ops.get_incident_history(self.id, self.charger_id)
        return list(view["incidents"])

    async def done_before(self, action: str, about: str = "") -> list[str]:
        """Incidents about the same connector (this one included) where this action was
        already applied; `about` narrows it (a configuration key). The fix did not last,
        or was not the fix: making it again is not a rule, it is a loop."""
        return [
            one["incident"]
            for one in await self.history()
            if one["connector"] == self.incident.connector_id
            # A step applied reads "<action> {parameters}: <answer>".
            and any(step.startswith(action + " {") and about in step for step in one["steps"])
        ]

    async def not_done_before(self, action: str, what: str, about: str = "") -> None:
        earlier = await self.done_before(action, about)
        if earlier:
            self.stop(
                EscalationCause.RECURRENCE,
                f"{what} was already done for this ({', '.join(earlier)}) and the problem "
                "is there again",
            )

    # --- Steps of the incident ---

    async def choose(self, runbook: str, reason: str) -> None:
        await self.ops.choose_runbook(self.id, runbook, reason)

    async def wait(self, seconds: float, reason: str) -> None:
        """Let time pass; longer than one wait of the tool: several, each on record."""
        left = float(seconds)
        while left > 0:
            await self.ops.wait(self.id, min(left, MAX_WAIT_S), reason)
            left -= MAX_WAIT_S

    async def restore(self, key: str, sheet_value: str) -> None:
        """Put a key back to the standard sheet's value: a dry-run, then the change."""
        change = {"key": key, "value": sheet_value, "reason": "the standard sheet's value"}
        dry = await self.ops.change_configuration(self.id, self.charger_id, **change, dry_run=True)
        if dry.get("outcome") != "dry_run":
            self.stop(EscalationCause.FAILED_VERIFICATION, f"dry-run of {key}: {dry}")
        done = await self.ops.change_configuration(
            self.id, self.charger_id, **change, dry_run=False
        )
        if (done.get("outcome"), done.get("answer")) != ("applied", "Accepted"):
            self.stop(EscalationCause.FAILED_VERIFICATION, f"{key} not changed: {done}")

    async def reset(self, kind: str, reason: str) -> str | None:
        """Ask for a Reset (it needs an approval), once no session runs on the charger.
        Returns the charger's answer; None: it left and got no answer. Blocked, declined
        or not sent: handed over."""
        await self._until_no_session()
        done = await self.ops.reset_charger(self.id, self.charger_id, kind, reason)
        if done.get("outcome") == "no_answer":
            return None
        if done.get("outcome") != "applied":
            self.stop(EscalationCause.FAILED_VERIFICATION, f"Reset {kind} not made: {done}")
        return str(done["answer"])

    async def _until_no_session(self) -> None:
        """A Reset is blocked while a session runs on the charger, on any connector. An
        operator waits for it to end and tries then (RB-03): the script looks every minute,
        for a quarter of an hour, rather than ask for a Reset it knows will be blocked."""
        for _ in range(SESSIONS_END_WITHIN_S // LOOK_AGAIN_S):
            charger = await self.charger()
            charging = [c for c in charger["connectors"] if c["status"] in IN_SESSION]
            if not charger["active_transactions"] and not charging:
                return
            await self.wait(LOOK_AGAIN_S, "a session runs on the charger: the Reset waits")

    async def rebooted(self, since: str | None) -> bool:
        """Wait for a BootNotification newer than `since`, up to REBOOT_WITHIN_S."""
        for _ in range(REBOOT_WITHIN_S // LOOK_EVERY_S):
            await self.wait(LOOK_EVERY_S, "the reboot")
            if newer((await self.charger())["last_boot"], since):
                return True
        return False

    async def unlock(self, reason: str) -> str:
        """UnlockConnector on the incident's connector: the charger's answer."""
        connector = self.incident.connector_id or 0
        done = await self.ops.unlock_connector(self.id, self.charger_id, connector, reason)
        if done.get("outcome") != "applied":
            self.stop(EscalationCause.FAILED_VERIFICATION, f"unlock not made: {done}")
        return str(done["answer"])

    async def escalate(self, family: str, diagnosis: str, close: bool = True) -> None:
        """Hand the problem to a technician, and close the incident as escalated unless
        the runbook has one more step to make first (`close=False`)."""
        connector = self.incident.connector_id
        done = await self.ops.escalate(self.id, self.charger_id, family, diagnosis, connector)
        if done.get("outcome") != "applied":
            self.stop(EscalationCause.FAILED_VERIFICATION, f"escalation not recorded: {done}")
        if close:
            await self.close(Closure.ESCALATED, diagnosis)

    async def set_availability(self, in_service: bool, reason: str) -> str:
        """ChangeAvailability on the incident's connector (it needs an approval): the
        charger's answer. Blocked, declined or not sent: handed over."""
        connector = self.incident.connector_id or 0
        done = await self.ops.change_availability(
            self.id, self.charger_id, connector, in_service, reason
        )
        if done.get("outcome") != "applied":
            self.stop(EscalationCause.FAILED_VERIFICATION, f"availability not changed: {done}")
        return str(done["answer"])

    async def close_transaction(self, transaction_id: int, reason: str) -> None:
        """Close a transaction in the CSMS's records (it needs an approval)."""
        done = await self.ops.close_transaction(self.id, self.charger_id, transaction_id, reason)
        if done.get("outcome") != "applied":
            self.stop(EscalationCause.FAILED_VERIFICATION, f"transaction not closed: {done}")

    async def verified(self, checked: str, summary: str) -> None:
        """The fix was checked and holds: on record, and the incident is closed."""
        done = await self.ops.record_verification(self.id, checked, passed=True)
        if done.get("outcome") != "recorded":
            self.stop(EscalationCause.FAILED_VERIFICATION, f"verification refused: {done}")
        await self.close(Closure.RESOLVED, summary)

    async def close(
        self, outcome: Closure, summary: str, check_again_in_minutes: float | None = None
    ) -> None:
        done = await self.ops.close_incident(
            self.id, outcome.value, summary, check_again_in_minutes
        )
        if done.get("outcome") != "closed":
            self.stop(EscalationCause.FAILED_VERIFICATION, f"could not close: {done}")


Runbook = Callable[[Case], Awaitable[None]]


class Level1:
    """Works the incidents it is given, each in a task of its own (a script does not make
    one charger wait for another). `runbooks`: what it knows, by symptom family."""

    def __init__(
        self,
        operations: Operations,
        incidents: IncidentLog,
        now: Clock,
        runbooks: Mapping[Symptom, Runbook],
        thresholds: Thresholds | None = None,
        next_level: Callable[[Incident], None] | None = None,
    ) -> None:
        """`thresholds`: those in force (the runbooks' own, unless given). `next_level`:
        who takes what the script hands over (the agent's queue); None: nobody behind it,
        a handed-over incident waits for a human."""
        self._ops = operations
        self._incidents = incidents
        self._now = now
        self._runbooks = runbooks
        self._thresholds = thresholds or Thresholds.rb00()
        self._next_level = next_level
        self._started: dict[str, datetime] = {}
        # Incidents in hand right now. An explicit state, for a run on virtual time: each
        # is inside a tool, waiting on the clock or for a command's answer.
        self.working = 0
        operations.usage_of = self._usage_of

    async def run(self, queue: "asyncio.Queue[Incident]") -> None:
        """Work incidents as they are handed over. Cancel the task to stop."""
        async with asyncio.TaskGroup() as tasks:
            while True:
                incident = await queue.get()
                tasks.create_task(self.work(incident))

    async def work(self, incident: Incident) -> None:
        """One incident, to its closure or to its handover."""
        if incident.status != Status.OPEN:
            return
        self.working += 1
        self._started[incident.id] = self._now()
        case = Case(self._ops, incident, self._thresholds, self._now)
        try:
            await self._first_checks(case)
            runbook = self._runbooks.get(incident.symptom)
            if runbook is None:
                case.stop(EscalationCause.NO_RULE, f"no rule for: {incident.symptom.value}")
            await runbook(case)
            if incident.status == Status.OPEN:
                case.stop(EscalationCause.NO_RULE, "the runbook's steps ended without a closure")
        except HandOver as stop:
            self._incidents.hand_over(
                incident.id, ACTOR, stop.cause, stop.summary, self._usage_of(incident.id)
            )
            if self._next_level is not None:
                # The same incident, open again for the next level, which reads on its
                # record what was seen and done so far.
                why = f"handed over by level 1 ({stop.cause.value}): {stop.summary}"
                self._incidents.reopen(incident.id, why, actor=ACTOR)
                self._next_level(incident)
        finally:
            self.working -= 1

    async def _first_checks(self, case: Case) -> None:
        """Before any runbook: is this a first, single occurrence? (RB-00, "History".)"""
        back = [e.details for e in case.incident.events if e.event == Event.REOPENED]
        # Back after somebody else was given it: theirs. Back after "resolved" or for a
        # follow-up the script asked for: the runbook looks again, and a fix it already
        # made is where it stops (Case.not_done_before).
        if back and back[-1]["previous_outcome"] not in (
            Closure.RESOLVED,
            Closure.NO_ACTION_NEEDED,
        ):
            case.stop(
                EscalationCause.RECURRENCE,
                f"back after it was {back[-1]['previous_outcome']}: {back[-1]['reason']}",
            )
        # The same symptom on another connector is one symptom seen twice (no meter
        # values on both connectors of a charger): each is worked by its runbook. Another
        # symptom on the same charger is not a clear case any more.
        others = [
            f"{one['incident']} ({one['symptom']})"
            for one in await case.history()
            if one["incident"] != case.id
            and one["status"] == Status.OPEN
            and one["symptom"] != case.incident.symptom
        ]
        if others:
            case.stop(
                EscalationCause.AMBIGUITY,
                f"{', '.join(others)} also open on {case.charger_id}: more than one symptom",
            )

    def _usage_of(self, incident_id: str) -> dict[str, Any]:
        """What goes with a closure or a handover: no model, so only the time it took."""
        started = self._started.get(incident_id)
        seconds = 0.0 if started is None else (self._now() - started).total_seconds()
        return {"model": None, "turns": 0, "total_tokens": 0, "cost_usd": 0.0, "seconds": seconds}


# --- Reading the views ---------------------------------------------------------------------


def far_from_sheet(value: str, sheet: str) -> bool:
    """RB-00, "Configuration far from the standard sheet", for an interval or a timeout:
    0 where the sheet has a positive value, or more than twice or less than half of it."""
    held, expected = int(value), int(sheet)
    if expected <= 0:
        return held != expected
    return held == 0 or held > 2 * expected or 2 * held < expected


def newer(text: str | None, than: str | None, or_equal: bool = False) -> bool:
    """Is the time `text` after `than`? A time that is missing is older than any."""
    if text is None:
        return False
    if than is None:
        return True
    one, other = datetime.fromisoformat(text), datetime.fromisoformat(than)
    return one >= other if or_equal else one > other
