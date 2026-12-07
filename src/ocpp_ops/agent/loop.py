"""The agent loop: one incident at a time, from its hand-over to its closure or to a human.

A turn is one request to the model. The model answers with tool calls; the loop runs them
through the MCP client, in order, and sends all their results back in one message. Nothing
else: every rule (guardrails, approval, verification before closing) is in the tools.

The loop adds the limits. An incident gets at most 15 turns, 200,000 tokens at their
billed weight (a cache read counts 0.1, a cache write 1.25) and 20 minutes on the run's
clock (time spent waiting for a human's approval does not count). At a limit
it stops and hands the incident to a human with a summary: a stuck agent costs a bounded
amount, and ends in a handover, not in a loop.

The conversation is append-only: the model's replies go back exactly as they came,
reasoning blocks included, and earlier messages are never edited.

On a virtual clock (the evaluation campaign), a model turn costs a fixed time: the clock
stands still while the real request is out, then the loop sleeps `turn_seconds` on it. An
incident's time then never depends on how fast the API answered that day.
"""

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from time import perf_counter
from typing import Any

from mcp import Client
from mcp.server.mcpserver import MCPServer

from ocpp_ops.agent.incidents import (
    EscalationCause,
    Event,
    Incident,
    IncidentLog,
    Status,
)
from ocpp_ops.agent.model import ModelClient, ModelError, ModelTurn, Stop, ToolCall, ToolSpec, Usage
from ocpp_ops.agent.operations import Operations
from ocpp_ops.agent.transcript import Transcript
from ocpp_ops.agent.views import incident_history_view
from ocpp_ops.clock import Clock, Sleep


@dataclass(frozen=True)
class Limits:
    """Per incident."""

    turns: int = 15
    tokens: int = 200_000  # at billed weight (Usage.billed_tokens), over every request
    # On the run's clock, approval waits excluded. Above the longest watch a runbook
    # asks for (10 minutes): the turn limit is what stops an agent that goes in circles.
    seconds: float = 1200.0


class State(StrEnum):
    """What the agent is doing. Explicit, so a virtual-time test knows when it is parked."""

    IDLE = "idle"  # no incident in hand
    MODEL = "model"  # waiting for the model's reply
    PAUSE = "pause"  # asleep on the clock for the fixed time a model turn costs
    TOOL = "tool"  # running a tool (which may wait: a command, an approval, a wait)


@dataclass
class Work:
    """One incident in hand: the conversation and what it has cost."""

    incident: Incident
    started: datetime
    approval_wait_before: float
    # How long the incident waited between its opening (or reopening) and the moment the
    # agent picked it up. Its own metric: not part of the incident's 20 minutes.
    queue_wait_s: float = 0.0
    messages: list[dict[str, Any]] = field(default_factory=list)
    transcribed: int = 0  # messages already written to the transcript
    turns: int = 0
    usage: Usage = field(default_factory=Usage)
    cost_usd: float = 0.0
    last_request_tokens: int = 0
    last_text: str = ""
    reminded: bool = False


REMINDER = (
    "The incident is still open. Continue with the tools, or close it with close_incident "
    "(resolved, escalated, or no action needed)."
)


class Agent:
    def __init__(
        self,
        server: MCPServer,
        model: ModelClient,
        operations: Operations,
        incidents: IncidentLog,
        system: str,
        now: Clock,
        limits: Limits | None = None,
        transcript: Transcript | None = None,
        sleep: Sleep | None = None,
        turn_seconds: float = 0.0,
    ) -> None:
        """`operations`: the same object the server's tools call; the loop reads from it
        how long each incident waited for a human, and gives it the usage to put in a
        closure. `transcript`: where every model request and reply is written, if given.
        `turn_seconds`, with `sleep`: what a model turn costs on a virtual clock (see the
        module's docstring). 0 in real time: the request has already taken its time."""
        if turn_seconds > 0 and sleep is None:
            raise ValueError("a turn that costs time needs the clock's sleep")
        self._server = server
        self._model = model
        self._operations = operations
        self._incidents = incidents
        self._system = system
        self._now = now
        self._limits = limits or Limits()
        self._transcript = transcript
        self._sleep = sleep
        self._turn_seconds = turn_seconds
        self._described = False  # the transcript's first line (model, prompt, tools)
        self._work: Work | None = None
        self.state = State.IDLE
        operations.usage_of = self._usage_of

    # --- Running ---

    async def run(self, queue: asyncio.Queue[Incident]) -> None:
        """Work incidents as they are handed over, one at a time. Cancel the task to stop.

        The MCP client is opened here and lives as long as the loop: it must be entered
        and left in the same task."""
        async with Client(self._server) as client:
            tools = await _tools(client)
            while True:
                incident = await queue.get()
                await self._work_on(client, tools, incident)

    async def work(self, incident: Incident) -> None:
        """One incident, with a client of its own (tests, and one-off uses)."""
        async with Client(self._server) as client:
            await self._work_on(client, await _tools(client), incident)

    async def _work_on(self, client: Client, tools: Sequence[ToolSpec], incident: Incident) -> None:
        if incident.status != Status.OPEN:
            return  # closed while it waited in the queue
        self._describe(tools)
        now = self._now()
        waited = self._operations.approval_wait_s[incident.id]
        queued = (now - _last_opening(incident)).total_seconds()
        work = Work(incident, now, waited, queue_wait_s=queued)
        work.messages.append({"role": "user", "content": hand_over(incident, now)})
        self._work = work
        try:
            while incident.status == Status.OPEN:
                limit = self._limit(work)
                if limit is not None:
                    self._hand_over(work, limit)
                    break
                await self._turn(client, tools, work)
        finally:
            self._work, self.state = None, State.IDLE

    async def _turn(self, client: Client, tools: Sequence[ToolSpec], work: Work) -> None:
        self.state = State.MODEL
        # For the transcript: what this request adds to the previous one (the model's own
        # replies are already there, in the lines of their requests).
        sent = [m for m in work.messages[work.transcribed :] if m["role"] == "user"]
        work.transcribed = len(work.messages) + 1  # ... and the reply that follows
        # Real time, for the record only: when the request left and how long it took (the
        # pace of the API across runs in parallel, which a run's clock cannot tell).
        sent_at, asked = datetime.now(UTC), perf_counter()
        try:
            reply = await self._model.turn(self._system, tools, work.messages)
        except ModelError as error:
            self._transcribe(work, sent, None, perf_counter() - asked, sent_at, str(error))
            self._hand_over(work, _cause_of(error), f"the model call failed: {error}")
            return
        self._count(work, reply)
        self._transcribe(work, sent, reply, perf_counter() - asked, sent_at)
        if self._turn_seconds > 0 and self._sleep is not None:
            self.state = State.PAUSE
            await self._sleep(self._turn_seconds)
        work.messages.append({"role": "assistant", "content": reply.content})
        if reply.stop == Stop.REFUSAL:
            self._hand_over(work, EscalationCause.MODEL_REFUSAL)
        elif reply.tool_calls:
            self.state = State.TOOL
            results = [await self._call(client, call, work) for call in reply.tool_calls]
            # Every result of the turn in one message, in the order of the calls.
            work.messages.append({"role": "user", "content": results})
        elif work.reminded:
            self._hand_over(work, EscalationCause.NO_CONCLUSION)
        else:
            # It answered in words and left the incident open: say so, once.
            work.reminded = True
            work.messages.append({"role": "user", "content": f"{REMINDER}\n{self._budget(work)}"})

    async def _call(self, client: Client, call: ToolCall, work: Work) -> dict[str, Any]:
        result = await client.call_tool(call.name, dict(call.arguments))
        if result.is_error or result.structured_content is None:
            # Bad arguments, an unknown tool: the server's own message.
            text = " ".join(block.text for block in result.content if hasattr(block, "text"))
        else:
            # The structured content, compact: the SDK's text form is pretty-printed, a
            # third longer than what the size limit of a result is measured on.
            text = json.dumps(result.structured_content, separators=(",", ":"), default=str)
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": call.id,
            "content": f"{text}\n{self._budget(work)}",
        }
        if result.is_error:
            block["is_error"] = True
        return block

    # --- Limits ---

    def _count(self, work: Work, reply: ModelTurn) -> None:
        work.turns += 1
        work.usage += reply.usage
        work.cost_usd += self._model.cost_usd(reply.usage)
        work.last_request_tokens = reply.usage.billed_tokens
        work.last_text = reply.text or work.last_text

    def _seconds(self, work: Work) -> float:
        """On the run's clock, without the time spent waiting for a human."""
        waited = self._operations.approval_wait_s[work.incident.id] - work.approval_wait_before
        return (self._now() - work.started).total_seconds() - waited

    def _limit(self, work: Work) -> EscalationCause | None:
        """Checked before each request, so a limit is never passed by a whole turn."""
        if work.turns >= self._limits.turns:
            return EscalationCause.TURN_LIMIT
        # The next request carries at least what the last one did, plus its reply.
        if work.usage.billed_tokens + work.last_request_tokens > self._limits.tokens:
            return EscalationCause.TOKEN_LIMIT
        if self._seconds(work) >= self._limits.seconds:
            return EscalationCause.TIME_LIMIT
        return None

    def _budget(self, work: Work) -> str:
        """What is used so far, at the end of every tool result: the model paces itself."""
        used, limit = self._seconds(work), self._limits.seconds
        return (
            f"[used so far: turn {work.turns}/{self._limits.turns}, "
            f"{work.usage.billed_tokens / 1000:.0f}K/{self._limits.tokens / 1000:.0f}K tokens, "
            f"{_clock(used)}/{_clock(limit)}]"
        )

    def _usage(self, work: Work) -> dict[str, Any]:
        return {
            "model": self._model.name,
            "turns": work.turns,
            "input_tokens": work.usage.input_tokens,
            "cache_write_tokens": work.usage.cache_write_tokens,
            "cache_read_tokens": work.usage.cache_read_tokens,
            "output_tokens": work.usage.output_tokens,
            "total_tokens": work.usage.total_tokens,  # raw: every token counted once
            "billed_tokens": work.usage.billed_tokens,  # what the token limit counts
            "cost_usd": round(work.cost_usd, 6),
            "seconds": round(self._seconds(work), 1),
            "queue_wait_s": round(work.queue_wait_s, 1),
        }

    def _usage_of(self, incident_id: str) -> Mapping[str, Any]:
        """For the tools: what goes in the closure of the incident in hand."""
        work = self._work
        return self._usage(work) if work and work.incident.id == incident_id else {}

    # --- Transcript ---

    def _describe(self, tools: Sequence[ToolSpec]) -> None:
        """Once per run: the model, its effort, the system prompt and the tools."""
        if self._transcript is None or self._described:
            return
        self._described = True
        effort = getattr(self._model, "effort", None)
        self._transcript.run(self._now(), self._model.name, effort, self._system, tools)

    def _transcribe(
        self,
        work: Work,
        sent: Sequence[Mapping[str, Any]],
        reply: ModelTurn | None,
        latency_s: float,
        sent_at: datetime,
        error: str | None = None,
    ) -> None:
        if self._transcript is None:
            return
        cost = 0.0 if reply is None else self._model.cost_usd(reply.usage)
        turn = work.turns if reply is not None else work.turns + 1
        self._transcript.request(
            self._now(), work.incident.id, turn, sent, reply, cost, latency_s, error, sent_at
        )

    # --- Handing over ---

    def _hand_over(self, work: Work, cause: EscalationCause, detail: str = "") -> None:
        """To a human, without a conclusion. The summary is built from the record, with no
        further model call: at a limit there is no budget left for one."""
        incident = work.incident
        [view] = incident_history_view([incident])["incidents"]
        steps = "; ".join(view["steps"]) or "nothing yet"
        parts = [
            f"Handed over ({cause.value}) after {work.turns} turns, "
            f"{work.usage.total_tokens:,} tokens ({work.usage.billed_tokens:,} at billed "
            f"weight), {_clock(self._seconds(work))}.",
            detail,
            f"On record: {steps}.",
            f"Last words: {work.last_text[:400]}" if work.last_text else "",
        ]
        summary = " ".join(part for part in parts if part)
        actor = self._operations.actor
        self._incidents.hand_over(incident.id, actor, cause, summary, self._usage(work))


def _cause_of(error: ModelError) -> EscalationCause:
    """Why a failed model request hands the incident over (model.ModelError's kinds)."""
    if error.account:
        return EscalationCause.ACCOUNT
    return EscalationCause.MODEL_UNAVAILABLE if error.transient else EscalationCause.ERROR


async def _tools(client: Client) -> list[ToolSpec]:
    """The server's tools as the model is told about them, in a fixed order (a stable
    request prefix is what lets the provider cache it)."""
    listing = await client.list_tools()
    tools = [
        ToolSpec(tool.name, tool.description or "", tool.input_schema) for tool in listing.tools
    ]
    return sorted(tools, key=lambda tool: tool.name)


def hand_over(incident: Incident, now: datetime) -> str:
    """The first message of an incident: what monitoring saw, in an operator's words, and
    what was already tried if it is not the first time."""
    opened = incident.events[0].details
    where = "the whole charger" if incident.connector_id in (None, 0) else incident.connector_id
    lines = [
        f"Incident {incident.id}, opened by monitoring.",
        f"Charger: {incident.charger_id}",
        f"Connector: {where}",
        f"Symptom: {incident.symptom.value}",
        f"Seen: {opened['detail']}",
        f"Rule that raised it: {opened['threshold']}",
        f"Time now: {now.isoformat(timespec='seconds')}",
    ]
    reopened = [e for e in incident.events if e.event == Event.REOPENED]
    if reopened:
        [view] = incident_history_view([incident])["incidents"]
        lines += [
            "",
            f"This incident was reopened: {reopened[-1].details['reason']} "
            f"(it had been closed as: {reopened[-1].details['previous_outcome']}).",
            "What is on its record: " + "; ".join(view["steps"]) + ".",
        ]
    lines += ["", f"Work it with the tools, under incident_id {incident.id}."]
    return "\n".join(str(line) for line in lines)


def _last_opening(incident: Incident) -> datetime:
    """When the incident was opened, or last reopened: when it started to wait for someone."""
    openings = [e.at for e in incident.events if e.event in (Event.OPENED, Event.REOPENED)]
    return openings[-1]


def _clock(seconds: float) -> str:
    whole = max(0, int(seconds))
    return f"{whole // 60}:{whole % 60:02d}"
