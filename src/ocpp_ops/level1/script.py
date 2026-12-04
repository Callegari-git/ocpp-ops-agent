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
- recurrence: the problem is back after it was resolved, or the same fix was already made;
- ambiguity: another incident is open on the same charger.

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
from ocpp_ops.agent.views import View
from ocpp_ops.clock import Clock

ACTOR = "script"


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

    async def history(self) -> list[View]:
        """The charger's incidents, this one included, oldest first."""
        view = await self.ops.get_incident_history(self.id, self.charger_id)
        return list(view["incidents"])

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
        """Ask for a Reset (it needs an approval). Returns the charger's answer; None: it
        left and got no answer. Blocked, declined or not sent: handed over."""
        done = await self.ops.reset_charger(self.id, self.charger_id, kind, reason)
        if done.get("outcome") == "no_answer":
            return None
        if done.get("outcome") != "applied":
            self.stop(EscalationCause.FAILED_VERIFICATION, f"Reset {kind} not made: {done}")
        return str(done["answer"])

    async def escalate(self, family: str, diagnosis: str) -> None:
        connector = self.incident.connector_id
        done = await self.ops.escalate(self.id, self.charger_id, family, diagnosis, connector)
        if done.get("outcome") != "applied":
            self.stop(EscalationCause.FAILED_VERIFICATION, f"escalation not recorded: {done}")
        await self.close(Closure.ESCALATED, diagnosis)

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
    ) -> None:
        self._ops = operations
        self._incidents = incidents
        self._now = now
        self._runbooks = runbooks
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
        case = Case(self._ops, incident)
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
        finally:
            self.working -= 1

    async def _first_checks(self, case: Case) -> None:
        """Before any runbook: is this a first, single occurrence? (RB-00, "History".)"""
        back = [e.details for e in case.incident.events if e.event == Event.REOPENED]
        # Reopened for a follow-up the script asked for itself is not a recurrence.
        if back and back[-1]["previous_outcome"] != Closure.NO_ACTION_NEEDED:
            case.stop(
                EscalationCause.RECURRENCE,
                f"back after it was {back[-1]['previous_outcome']}: {back[-1]['reason']}",
            )
        others = [
            one["incident"]
            for one in await case.history()
            if one["incident"] != case.id and one["status"] == Status.OPEN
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
