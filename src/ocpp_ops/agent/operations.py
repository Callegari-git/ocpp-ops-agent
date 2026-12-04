"""What each operator tool does: bounded reads, guarded actions, and the incident log.

Every operation takes the incident it is made under. A read is free and returns a bounded
view (views.py). An action goes through the guardrails (guardrails.py) before anything is
sent: blocked, or sent for a human's approval (approval.py), or applied; and through the
guardrails again after an approval, because things change while a human decides. Every
step is written to the incident log.

This is the only path from the agent (and, in week 4, from the level-1 script) to the CSMS:
the same guardrails for both. The MCP server (mcp_server.py) only gives these operations
names and schemas.

Results are plain dictionaries with an "outcome" where something was attempted:
  applied (with the charger's answer) / dry_run / blocked (a guardrail: rule, reason) /
  refused (the approver said no) / no_answer_from_approver / no_answer (the charger) /
  not_sent (the charger is not connected) / error.
"""

from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar

from ocpp.v16.enums import AvailabilityType, ResetType

from ocpp_ops.agent.approval import (
    APPROVAL_TIMEOUT_S,
    NO_ANSWER_MARK,
    Answer,
    ApprovalRequest,
    Approver,
    ask,
)
from ocpp_ops.agent.detector import Detector
from ocpp_ops.agent.guardrails import (
    Action,
    Blocked,
    DryRun,
    Facts,
    Kind,
    NeedsApproval,
    ResetAnswer,
    ResetDone,
    decide,
    incident_not_open,
)
from ocpp_ops.agent.incidents import Closure, Event, Incident, IncidentEvent, IncidentLog, Status
from ocpp_ops.agent.views import (
    View,
    charger_view,
    configuration_view,
    fleet_view,
    incident_history_view,
    maintenance_view,
    message_view,
    runbook_index,
    runbook_view,
    sheet_view,
    transaction_view,
)
from ocpp_ops.clock import Clock, Sleep
from ocpp_ops.csms.central_system import CentralSystem
from ocpp_ops.csms.commands import (
    ChargerCallError,
    ChargerNotConnectedError,
    CommandError,
    CommandTimeoutError,
)
from ocpp_ops.csms.escalation import EscalationFamily
from ocpp_ops.csms.registry import ConfigurationKey
from ocpp_ops.fleet.config import ChargerSpec
from ocpp_ops.fleet.reference import model_name
from ocpp_ops.fleet.status_rows import rows_from_registry
from ocpp_ops.message_log import read_log

MAX_WAIT_S = 180.0  # one wait; longer ones are several calls, each on record
# A change to one of these only shows once the charger has acted on it: RB-00 asks to wait
# 2 x the interval before judging.
INTERVAL_KEYS = frozenset({"HeartbeatInterval", "MeterValueSampleInterval", "ConnectionTimeOut"})
NOT_SENT = "not sent: the charger is not connected"
NO_ANSWER = ResetAnswer.NO_ANSWER.value


class _Stop(Exception):
    """Ends an operation early with the result to return (an unknown incident, bad input)."""

    def __init__(self, view: View) -> None:
        super().__init__(view.get("reason", ""))
        self.view = view


def _error(reason: str, **more: Any) -> _Stop:
    return _Stop({"outcome": "error", "reason": reason, **more})


P = ParamSpec("P")
T = TypeVar("T")


def _operation(
    method: Callable[Concatenate["Operations", P], Awaitable[View]],
) -> Callable[Concatenate["Operations", P], Awaitable[View]]:
    """An operation always returns a result: a _Stop raised inside becomes that result."""

    @wraps(method)
    async def run(self: "Operations", *args: P.args, **kwargs: P.kwargs) -> View:
        try:
            view = await method(self, *args, **kwargs)
        except _Stop as stop:
            view = stop.view
        if self._settle:
            # On virtual time, a sleep of 0 s only ends once the run is at rest again:
            # what the charger does after its answer (a StatusNotification, a reboot) is
            # then on record before the next tool reads anything.
            await self._clock_sleep(0)
        return view

    return run


class Operations:
    def __init__(
        self,
        central_system: CentralSystem,
        specs: Sequence[ChargerSpec],
        heartbeat_interval: int,
        sheets: Mapping[str, Mapping[str, str]],
        message_log: Path,
        incidents: IncidentLog,
        detector: Detector,
        approver: Approver,
        now: Clock,
        sleep: Sleep,
        runbooks: Path,
        actor: str,
        approval_timeout_s: float = APPROVAL_TIMEOUT_S,
        reboot_wait_s: float = 180.0,
        settle: bool = False,
    ) -> None:
        """`sheets`: each charger's standard sheet. `message_log`: the CSMS's JSONL log.
        `actor`: who works the incidents ("agent:<model>", "script"), for the log.
        `settle`: for runs on virtual time. Every operation then ends with a sleep of 0 s
        on the clock, so the next one never depends on how fast the machine delivered what
        the charger sent meanwhile. Off in real time, where nothing waits for it."""
        self._csms = central_system
        self._specs = list(specs)
        self._heartbeat_interval = heartbeat_interval
        self._sheets = sheets
        self._message_log = message_log
        self._incidents = incidents
        self._detector = detector
        self._approver = approver
        self._now = now
        self._sleep = sleep
        self._runbooks = runbooks
        self.actor = actor
        self._approval_timeout_s = approval_timeout_s
        self._reboot_wait_s = reboot_wait_s
        self._settle = settle
        # Operations waiting on the clock right now (a wait, an approval's timeout). An
        # explicit state, for a run on virtual time: a tool in progress with this at 0 is
        # waiting for an answer, not for time to pass.
        self.asleep = 0
        # Commands of these operations that the CSMS has not finished with (sent, or
        # waiting their turn behind another command to the same charger). Its own count:
        # a script and an agent share a CSMS, and each must know what it is waiting for.
        self.commanding = 0
        # Seconds each incident spent waiting for a human: not counted in its time limit.
        self.approval_wait_s: dict[str, float] = defaultdict(float)
        # What the work on an incident has cost so far (turns, tokens...), for its closure.
        # Whoever works the incidents sets it (the agent loop); nothing by default.
        self.usage_of: Callable[[str], Mapping[str, Any]] = lambda incident_id: {}

    async def _command(self, command: Awaitable[T]) -> T:
        """Every command to the CSMS goes through here (see `commanding`)."""
        self.commanding += 1
        try:
            return await command
        finally:
            self.commanding -= 1

    async def _clock_sleep(self, seconds: float) -> None:
        """Every wait of the operations on the clock goes through here (see `asleep`)."""
        self.asleep += 1
        try:
            await self._sleep(seconds)
        finally:
            self.asleep -= 1

    # --- Reads: free, bounded, on record ---

    @_operation
    async def list_chargers(self, incident_id: str, only_notable: bool = True) -> View:
        rows = rows_from_registry(self._specs, self._csms.registry, self._heartbeat_interval)
        view = fleet_view(rows, self._now(), only_notable)
        return self._read(incident_id, "list_chargers", {"only_notable": only_notable}, view)

    @_operation
    async def get_charger(self, incident_id: str, charger_id: str) -> View:
        state = self._csms.registry.get(charger_id)
        view = charger_view(state, self._heartbeat_interval, self._now())
        return self._read(incident_id, "get_charger", {"charger_id": charger_id}, view)

    @_operation
    async def get_messages(
        self,
        incident_id: str,
        charger_id: str,
        connector_id: int | None = None,
        types: Sequence[str] | None = None,
        last_minutes: float | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 20,
    ) -> View:
        """Time window: the last `last_minutes`, or `since` / `until` as ISO timestamps."""
        start = _timestamp(since, "since")
        if last_minutes is not None:
            start = self._now() - timedelta(minutes=last_minutes)
        records = read_log(self._message_log)
        view = message_view(
            records, charger_id, connector_id, types, start, _timestamp(until, "until"), limit
        )
        arguments = {
            "charger_id": charger_id,
            "connector_id": connector_id,
            "types": list(types) if types else None,
            "last_minutes": last_minutes,
            "since": since,
            "until": until,
            "limit": limit,
        }
        return self._read(incident_id, "get_messages", arguments, view)

    @_operation
    async def get_transactions(
        self, incident_id: str, charger_id: str, connector_id: int | None = None
    ) -> View:
        state = self._csms.registry.get(charger_id)
        view = transaction_view(state, read_log(self._message_log), connector_id)
        arguments = {"charger_id": charger_id, "connector_id": connector_id}
        return self._read(incident_id, "get_transactions", arguments, view)

    @_operation
    async def get_configuration(
        self, incident_id: str, charger_id: str, keys: Sequence[str] | None = None
    ) -> View:
        """Asks the charger (GetConfiguration): the values it holds now, next to the sheet."""
        wanted = list(keys) if keys else None
        try:
            result = await self._command(self._csms.get_configuration(charger_id, wanted))
        except CommandError as error:
            view = {"outcome": _outcome(_failure(error)), "reason": str(error)}
        else:
            view = configuration_view(charger_id, result, self._sheets.get(charger_id, {}))
        arguments = {"charger_id": charger_id, "keys": wanted}
        return self._read(incident_id, "get_configuration", arguments, view)

    @_operation
    async def get_standard_sheet(self, incident_id: str, charger_id: str) -> View:
        spec = next((spec for spec in self._specs if spec.id == charger_id), None)
        if spec is None:
            raise _error(f"no charger {charger_id} in the fleet")
        view = sheet_view(model_name(spec.vendor, spec.model), self._sheets.get(charger_id, {}))
        return self._read(incident_id, "get_standard_sheet", {"charger_id": charger_id}, view)

    @_operation
    async def get_maintenance_schedule(self, incident_id: str, charger_id: str) -> View:
        windows = self._csms.maintenance.windows(charger_id)
        view = maintenance_view(charger_id, windows, self._now())
        arguments = {"charger_id": charger_id}
        return self._read(incident_id, "get_maintenance_schedule", arguments, view)

    @_operation
    async def get_incident_history(
        self, incident_id: str, charger_id: str, connector_id: int | None = None
    ) -> View:
        """Earlier and current incidents of the charger (of one connector, if given)."""
        incidents = [
            incident
            for incident in self._incidents.for_charger(charger_id)
            if connector_id is None or incident.connector_id == connector_id
        ]
        view = incident_history_view(incidents)
        arguments = {"charger_id": charger_id, "connector_id": connector_id}
        return self._read(incident_id, "get_incident_history", arguments, view)

    @_operation
    async def list_runbooks(self) -> View:
        return runbook_index(self._runbooks)

    @_operation
    async def read_runbook(self, name: str) -> View:
        return runbook_view(self._runbooks, name)

    @_operation
    async def wait(self, incident_id: str, seconds: float, reason: str) -> View:
        """Let time pass (at most MAX_WAIT_S) before verifying, and say what the incident's
        charger sent meanwhile."""
        incident = self._incident(incident_id)
        seconds = max(1.0, min(float(seconds), MAX_WAIT_S))
        started = self._now()
        await self._clock_sleep(seconds)
        meanwhile = [
            record.action or record.message_type
            for record in read_log(self._message_log)
            if record.charger_id == incident.charger_id
            and record.timestamp > started
            and record.message_type in ("CALL", "CONNECTED", "DISCONNECTED")
            and record.direction != "out"
        ]
        view: View = {
            "waited_s": seconds,
            "charger": incident.charger_id,
            "received_meanwhile": dict(sorted(Counter(meanwhile).items())),
        }
        return self._read(incident_id, "wait", {"seconds": seconds, "reason": reason}, view)

    def _read(self, incident_id: str, tool: str, arguments: Mapping[str, Any], view: View) -> View:
        """A read is evidence: it goes on the incident's record (what was asked and how
        much was shown, not the result itself)."""
        incident = self._incident(incident_id)
        if incident.status == Status.OPEN:
            shown = str(view.get("shown", view.get("outcome", "")))
            self._record(
                incident, Event.EVIDENCE_READ, tool=tool, arguments=dict(arguments), shown=shown
            )
        return view

    # --- The incident's own steps ---

    @_operation
    async def choose_runbook(self, incident_id: str, runbook: str, reason: str) -> View:
        """`runbook`: a name from list_runbooks, or its number ("RB-02")."""
        incident = self._open(incident_id)
        names = [entry["name"] for entry in runbook_index(self._runbooks)["runbooks"]]
        chosen = [name for name in names if runbook in (name, name[:5])]
        if not chosen:
            raise _error(f"no runbook named {runbook}", runbooks=names)
        self._record(incident, Event.RUNBOOK_CHOSEN, runbook=chosen[0], reason=reason)
        return {"outcome": "recorded", "runbook": chosen[0]}

    @_operation
    async def record_verification(self, incident_id: str, checked: str, passed: bool) -> View:
        """What was checked after acting, and whether the behaviour followed. Refused when
        it is too early to tell (RB-00, "Waiting before you verify")."""
        incident = self._open(incident_id)
        last = _last_change(incident)
        waited = 0.0 if last is None else (self._now() - last.at).total_seconds()
        needed = _settle_seconds(last)
        if last is not None:
            await self._look_after(last.at)
        if passed and waited < needed:
            key = last.details["parameters"]["key"] if last else ""
            early = Blocked(
                "too_early_to_verify",
                f"{key} was changed {waited:.0f} s ago: its effect only shows after 2 x the "
                f"interval ({needed:.0f} s). {needed - waited:.0f} s to go.",
                "that time has passed (see the wait tool)",
            )
            return self._block(incident, "record_verification", early)
        self._record(
            incident,
            Event.VERIFICATION,
            checked=checked,
            passed=bool(passed),
            waited_s=round(waited),
            symptom_present=self._detector.present(incident.key),
        )
        return {"outcome": "recorded", "passed": bool(passed), "waited_s": round(waited)}

    async def _look_after(self, moment: datetime) -> None:
        """Wait until monitoring has looked after `moment`, so that what it saw is about
        the charger as the last action left it, not as it was just before. At most one
        period of the detector (a few seconds). Nothing to wait for when the detector is
        not running: its last look is then all there is."""
        while (due := self._detector.next_look_at) is not None:
            looked = self._detector.looked_at
            if looked is not None and looked > moment:
                return
            # To the next look, and at least a little: in real time the detector's own
            # sleep and this one end in no fixed order.
            await self._clock_sleep(max((due - self._now()).total_seconds(), 0.1))

    @_operation
    async def close_incident(
        self,
        incident_id: str,
        outcome: str,
        summary: str,
        check_again_in_minutes: float | None = None,
    ) -> View:
        """`outcome`: resolved / escalated / no action needed. `check_again_in_minutes`
        (with "no action needed" only): look again then if the symptom is still there."""
        incident = self._open(incident_id)
        closure = _closure(outcome)
        if check_again_in_minutes is not None and closure != Closure.NO_ACTION_NEEDED:
            raise _error("check_again_in_minutes only goes with 'no action needed'")
        refusal = _may_close(incident, closure)
        if refusal is not None:
            return self._block(incident, "close_incident", refusal)
        again = None
        if check_again_in_minutes is not None:
            again = timedelta(minutes=max(1.0, min(float(check_again_in_minutes), 24 * 60)))
        usage = self.usage_of(incident.id)
        self._incidents.close(incident.id, self.actor, closure, summary, again, usage)
        return {"outcome": "closed", "as": closure.value}

    # --- Actions: guardrails, approval, the CSMS, the record ---

    @_operation
    async def change_configuration(
        self, incident_id: str, charger_id: str, key: str, value: str, reason: str, dry_run: bool
    ) -> View:
        """With dry_run: reads the key, says what would happen, changes nothing. A dry-run
        of the same key and value must come first."""
        incident = self._open(incident_id)
        action = Action(
            Kind.CHANGE_CONFIGURATION, charger_id, key=key, value=str(value), dry_run=dry_run
        )

        async def facts() -> Facts:
            return self._facts(incident, await self._key(charger_id, key))

        if dry_run:
            return self._dry_run(incident, action, await facts(), reason)

        async def send() -> str:
            result = await self._csms.change_configuration(charger_id, key, str(value))
            return result.status.value

        return await self._act(
            incident, action, {"key": key, "value": str(value)}, reason, facts, send
        )

    @_operation
    async def change_availability(
        self, incident_id: str, charger_id: str, connector_id: int, in_service: bool, reason: str
    ) -> View:
        """`in_service`: True puts the connector (0: the whole charger) back in service,
        False takes it out. During a session the charger answers Scheduled."""
        incident = self._open(incident_id)
        action = Action(
            Kind.CHANGE_AVAILABILITY, charger_id, connector_id=connector_id, in_service=in_service
        )
        kind = AvailabilityType.operative if in_service else AvailabilityType.inoperative

        async def send() -> str:
            result = await self._csms.change_availability(charger_id, connector_id, kind)
            return result.status.value

        return await self._act(
            incident,
            action,
            {"in_service": bool(in_service)},
            reason,
            self._facts_of(incident, action),
            send,
        )

    @_operation
    async def unlock_connector(
        self, incident_id: str, charger_id: str, connector_id: int, reason: str
    ) -> View:
        incident = self._open(incident_id)
        action = Action(Kind.UNLOCK_CONNECTOR, charger_id, connector_id=connector_id)

        async def send() -> str:
            return (await self._csms.unlock_connector(charger_id, connector_id)).status.value

        return await self._act(incident, action, {}, reason, self._facts_of(incident, action), send)

    @_operation
    async def reset_charger(
        self, incident_id: str, charger_id: str, kind: str, reason: str
    ) -> View:
        """`kind`: soft or hard."""
        incident = self._open(incident_id)
        types = {reset.value.lower(): reset for reset in ResetType}
        if kind.lower() not in types:
            raise _error(f"a Reset is soft or hard, not {kind}")
        reset_type = types[kind.lower()]
        action = Action(Kind.RESET, charger_id, reset_type=reset_type)

        async def send() -> str:
            return (await self._csms.reset(charger_id, reset_type)).status.value

        parameters = {"type": reset_type.value}
        return await self._act(
            incident, action, parameters, reason, self._facts_of(incident, action), send
        )

    @_operation
    async def close_transaction(
        self, incident_id: str, charger_id: str, transaction_id: int, reason: str
    ) -> View:
        """Close a transaction in the CSMS's own records, with an estimated end (the last
        known meter reading). Nothing is sent to the charger."""
        incident = self._open(incident_id)
        action = Action(Kind.CLOSE_TRANSACTION, charger_id, transaction_id=transaction_id)

        async def send() -> str:
            closed = self._csms.reconcile_transaction(charger_id, transaction_id, reason)
            return f"closed at {closed.meter_stop} Wh (estimated)"

        parameters = {"transaction_id": transaction_id}
        return await self._act(
            incident, action, parameters, reason, self._facts_of(incident, action), send
        )

    @_operation
    async def escalate(
        self,
        incident_id: str,
        charger_id: str,
        family: str,
        diagnosis: str,
        connector_id: int | None = None,
    ) -> View:
        """Hand the problem to a technician, with a diagnosis they can act on."""
        incident = self._open(incident_id)
        families = {member.value: member for member in EscalationFamily}
        if family not in families:
            raise _error(f"no escalation family {family!r}", families=list(families))
        chosen = families[family]
        action = Action(
            Kind.ESCALATE, charger_id, connector_id=connector_id, family=chosen, diagnosis=diagnosis
        )

        async def send() -> str:
            self._csms.escalate(charger_id, chosen, diagnosis, connector_id)
            self._incidents.escalate(incident.id, self.actor, chosen.value, diagnosis)
            return "recorded"

        parameters = {"family": chosen.value, "connector_id": connector_id}
        return await self._act(
            incident, action, parameters, diagnosis, self._facts_of(incident, action), send
        )

    # --- How an action goes ---

    async def _act(
        self,
        incident: Incident,
        action: Action,
        parameters: Mapping[str, Any],
        reason: str,
        facts: Callable[[], Awaitable[Facts]],
        send: Callable[[], Awaitable[str]],
    ) -> View:
        name = action.kind.value
        # On record: the parameters and, for an action on a connector, which one (0: the
        # whole charger). An incident's line only says which connector the incident is
        # about; the audit trail must also say where the action went, and monitoring
        # reads it (a connector taken out of service under an escalation).
        on_record = dict(parameters)
        if action.connector_id is not None:
            on_record.setdefault("connector_id", action.connector_id)
        decision = decide(action, await facts())
        self._record(
            incident,
            Event.ACTION_PROPOSED,
            action=name,
            parameters=on_record,
            reason=reason,
            dry_run=False,
            needs_approval=isinstance(decision, NeedsApproval),
        )
        if isinstance(decision, Blocked):
            return self._block(incident, name, decision)
        if isinstance(decision, NeedsApproval):
            answer = await self._approval(incident, action, parameters, reason)
            if answer != Answer.APPROVED:
                return self._refused(incident, name, answer)
            self._record(incident, Event.ACTION_APPROVED, action=name, approver=self._approver.name)
            # Things change while a human decides (a session starts, a maintenance window
            # opens): the rules again, just before sending.
            again = decide(action, await facts())
            if isinstance(again, Blocked):
                return self._block(incident, name, again)
        try:
            answer_text = await self._command(send())
        except CommandError as error:
            answer_text = _failure(error)
        self._record(
            incident,
            Event.ACTION_APPLIED,
            action=name,
            parameters=on_record,
            answer=answer_text,
        )
        return {"outcome": _outcome(answer_text), "action": name, "answer": answer_text}

    def _dry_run(self, incident: Incident, action: Action, facts: Facts, reason: str) -> View:
        key, value = action.key or "", action.value or ""
        held = facts.configuration.get(key)
        decision = decide(action, facts)
        parameters = {"key": key, "value": value, "current": held.value if held else None}
        self._record(
            incident,
            Event.ACTION_PROPOSED,
            action=action.kind.value,
            parameters=parameters,
            reason=reason,
            dry_run=True,
            needs_approval=isinstance(decision, NeedsApproval),
        )
        if isinstance(decision, Blocked):
            return self._block(incident, action.kind.value, decision)
        return {
            "outcome": "dry_run",
            "nothing_was_changed": True,
            "key": key,
            "current_value": parameters["current"],
            "requested_value": value,
            "standard_sheet_value": facts.sheet.get(key),
            "would_need_approval": isinstance(decision, NeedsApproval),
        }

    async def _approval(
        self, incident: Incident, action: Action, parameters: Mapping[str, Any], reason: str
    ) -> Answer:
        request = ApprovalRequest(
            incident.id,
            action.kind.value,
            action.charger_id,
            action.connector_id,
            parameters,
            reason,
        )
        asked_at = self._now()
        answer = await ask(self._approver, request, self._clock_sleep, self._approval_timeout_s)
        self.approval_wait_s[incident.id] += (self._now() - asked_at).total_seconds()
        return answer

    def _refused(self, incident: Incident, name: str, answer: Answer) -> View:
        if answer == Answer.NO_ANSWER:
            approver = f"{self._approver.name} {NO_ANSWER_MARK}"
            self._record(incident, Event.ACTION_REFUSED, action=name, approver=approver)
            waited = f"{self._approval_timeout_s:g} s"
            return {
                "outcome": "no_answer_from_approver",
                "action": name,
                "reason": f"Nobody answered within {waited}. Nothing was sent.",
            }
        self._record(incident, Event.ACTION_REFUSED, action=name, approver=self._approver.name)
        return {
            "outcome": "refused",
            "action": name,
            "reason": "The approver declined. Nothing was sent.",
        }

    def _block(self, incident: Incident, name: str, blocked: Blocked) -> View:
        if incident.status == Status.OPEN:  # nothing is written on a closed incident
            self._record(
                incident,
                Event.ACTION_BLOCKED,
                action=name,
                rule=blocked.rule,
                reason=blocked.reason,
            )
        return {
            "outcome": "blocked",
            "action": name,
            "rule": blocked.rule,
            "reason": blocked.reason,
            "allowed_when": blocked.allowed_when,
        }

    # --- What the guardrails look at ---

    def _facts_of(self, incident: Incident, action: Action) -> Callable[[], Awaitable[Facts]]:
        async def facts() -> Facts:
            return self._facts(incident)

        return facts

    def _facts(
        self, incident: Incident, configuration: Mapping[str, ConfigurationKey] | None = None
    ) -> Facts:
        """About the incident's own charger (an action on another one is blocked for that)."""
        state = self._csms.registry.get(incident.charger_id)
        connectors = {} if state is None else {
            i: (connector.status, connector.error_code) for i, connector in state.connectors.items()
        }  # fmt: skip
        active = {} if state is None else {
            transaction.id: transaction.connector_id
            for transaction in state.active_transactions.values()
        }  # fmt: skip
        chosen = [e.details["runbook"] for e in incident.events if e.event == Event.RUNBOOK_CHOSEN]
        return Facts(
            now=self._now(),
            incident_charger_id=incident.charger_id,
            incident_open=incident.status == Status.OPEN,
            runbook=chosen[-1][:5] if chosen else None,
            symptom_present=self._detector.present(incident.key),
            connected=state is not None and state.connected,
            connectors=connectors,
            active_transactions=active,
            last_boot=None if state is None else state.boot_time,
            windows=self._csms.maintenance.windows(incident.charger_id),
            sheet=self._sheets.get(incident.charger_id, {}),
            configuration=configuration or {},
            dry_runs=_dry_runs(incident),
            resets=_resets(incident),
            escalations=_escalations(incident),
            reboot_wait_s=self._reboot_wait_s,
        )

    async def _key(self, charger_id: str, key: str) -> dict[str, ConfigurationKey]:
        """The key as the charger holds it now (empty: it does not know it)."""
        try:
            result = await self._command(self._csms.get_configuration(charger_id, [key]))
        except CommandError as error:
            answer = _failure(error)
            raise _Stop(
                {"outcome": _outcome(answer), "reason": f"could not read {key}: {answer}"}
            ) from error
        return {entry.key: entry for entry in result.configuration}

    # --- The incident log ---

    def _incident(self, incident_id: str) -> Incident:
        known = {incident.id: incident for incident in self._incidents.incidents()}
        if incident_id not in known:
            raise _error(f"unknown incident {incident_id}")
        return known[incident_id]

    def _open(self, incident_id: str) -> Incident:
        """For what changes the incident: it must be open. (Actions on a closed one are
        answered by the guardrails, as blocked.)"""
        incident = self._incident(incident_id)
        if incident.status != Status.OPEN:
            raise _Stop(self._block(incident, "any", incident_not_open()))
        return incident

    def _record(self, incident: Incident, event: Event, **details: Any) -> IncidentEvent:
        return self._incidents.record(incident.id, event, self.actor, **details)


# --- Reading an incident's record -------------------------------------------------------------


def _since_opening(incident: Incident) -> list[IncidentEvent]:
    """The events of the incident's current run: since it was opened or last reopened."""
    starts = [i for i, e in enumerate(incident.events) if e.event in (Event.OPENED, Event.REOPENED)]
    return incident.events[starts[-1] :]


def _applied(events: Sequence[IncidentEvent], action: str | None = None) -> list[IncidentEvent]:
    return [
        e
        for e in events
        if e.event == Event.ACTION_APPLIED and (action is None or e.details["action"] == action)
    ]


def _dry_runs(incident: Incident) -> list[DryRun]:
    """Dry-runs that were not blocked (a blocked one is followed by its block)."""
    events = incident.events
    made = []
    for i, event in enumerate(events):
        if event.event != Event.ACTION_PROPOSED or not event.details["dry_run"]:
            continue
        blocked = i + 1 < len(events) and events[i + 1].event == Event.ACTION_BLOCKED
        if not blocked:
            p = event.details["parameters"]
            made.append(DryRun(p["key"], p["value"], p["current"]))
    return made


def _resets(incident: Incident) -> list[ResetDone]:
    """Resets that left for the charger: answered, or not answered (it may have acted)."""
    answers = {answer.value: answer for answer in ResetAnswer}
    return [
        ResetDone(ResetType(e.details["parameters"]["type"]), e.at, answers[e.details["answer"]])
        for e in _applied(incident.events, Kind.RESET.value)
        if e.details["answer"] in answers
    ]


def _escalations(incident: Incident) -> list[tuple[EscalationFamily, int | None]]:
    made = [e.details["parameters"] for e in _applied(incident.events, Kind.ESCALATE.value)]
    return [(EscalationFamily(p["family"]), p["connector_id"]) for p in made]


def _last_change(incident: Incident) -> IncidentEvent | None:
    """The last action that changed something (an escalation changes nothing on site)."""
    changes = [
        e for e in _applied(_since_opening(incident)) if e.details["action"] != Kind.ESCALATE.value
    ]
    return changes[-1] if changes else None


def _settle_seconds(last: IncidentEvent | None) -> float:
    """How long after `last` a verification can tell: 2 x the new interval after an
    accepted change of an interval key, nothing otherwise."""
    if last is None or last.details["action"] != Kind.CHANGE_CONFIGURATION.value:
        return 0.0
    parameters = last.details["parameters"]
    if parameters["key"] not in INTERVAL_KEYS or last.details["answer"] != "Accepted":
        return 0.0
    return 2.0 * int(parameters["value"]) if parameters["value"].isdigit() else 0.0


def _may_close(incident: Incident, closure: Closure) -> Blocked | None:
    """RB-00's lifecycle: verify before closing as resolved, escalate before closing as
    escalated, and "no action needed" means no action was taken."""
    events = _since_opening(incident)
    change = _last_change(incident)
    if closure == Closure.RESOLVED:
        after = events if change is None else events[events.index(change) :]
        if not any(e.event == Event.VERIFICATION and e.details["passed"] for e in after):
            return Blocked(
                "close_without_verification",
                "Closing as resolved needs a verification that passed after the last action.",
                "a verification has been recorded as passed",
            )
    elif closure == Closure.ESCALATED:
        if not _applied(events, Kind.ESCALATE.value):
            return Blocked(
                "close_without_escalation",
                "Closing as escalated needs an escalation in this incident.",
                "the problem has been escalated with a family and a diagnosis",
            )
    elif change is not None:
        return Blocked(
            "close_as_no_action_after_an_action",
            f"An action was applied in this incident ({change.details['action']}): close it "
            "as resolved or escalated.",
        )
    return None


def _closure(outcome: str) -> Closure:
    closures = {closure.value: closure for closure in Closure}
    normal = outcome.strip().lower().replace("_", " ")
    if normal not in closures:
        raise _error(f"no closure {outcome!r}", closures=list(closures))
    return closures[normal]


def _timestamp(text: str | None, name: str) -> datetime | None:
    if text is None:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError as error:
        raise _error(f"{name} must be an ISO timestamp, e.g. 2026-12-01T12:00:00+00:00") from error


def _failure(error: CommandError) -> str:
    """A command that got no usable answer, as the answer text on record."""
    if isinstance(error, ChargerNotConnectedError):
        return NOT_SENT
    if isinstance(error, CommandTimeoutError):
        return NO_ANSWER  # it left: the charger may have acted on it
    if isinstance(error, ChargerCallError):
        return f"error: {error.error_code}"
    return f"error: {error}"


def _outcome(answer: str) -> str:
    if answer == NOT_SENT:
        return "not_sent"
    if answer == NO_ANSWER:
        return "no_answer"
    return "error" if answer.startswith("error: ") else "applied"
