"""When a run on virtual time is at rest: nothing is in flight, so time may move.

Asked only while the event loop is idle (idle_loop.py): every task is then parked, and the
question is whether one of them waits for something that real time will bring. Everything
on our OCPP link is a CALL or its answer, so "no CALL waiting for its answer" covers the
frames; connections opening and closing have their own explicit states.

This is on the ground-truth side (it reads the fault engine): a frame a fault dropped will
never be answered, and only the engine knows. The agent package never imports it.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ocpp_ops.agent.loop import Agent, State
from ocpp_ops.agent.operations import Operations
from ocpp_ops.charger.charger import LinkState, VirtualCharger
from ocpp_ops.csms.central_system import CentralSystem
from ocpp_ops.csms.registry import Registry
from ocpp_ops.faults.engine import FaultEngine
from ocpp_ops.level1.script import Level1
from ocpp_ops.virtual_time import ManualTime


def link_at_rest(charger: VirtualCharger) -> bool:
    """Waiting (asleep) or online: not connecting, booting or tearing a session down."""
    return charger.link_state in (LinkState.WAITING, LinkState.ONLINE)


def csms_agrees(charger: VirtualCharger, registry: Registry) -> bool:
    """The CSMS sees the charger connected exactly when it is: the CSMS has also finished
    with a connection the charger closed (its DISCONNECTED line is written)."""
    state = registry.get(charger.id)
    return (state.connected if state is not None else False) == charger.connected


def call_at_rest(charger: VirtualCharger, dropped: set[str], holding: int) -> bool:
    """The charger's CALL in flight, if any, is not an answer on its way: its frame (or
    its answer) was dropped by a fault, or a fault holds a frame of the charger."""
    pending = charger.pending_call
    return pending is None or pending in dropped or holding > 0


def command_at_rest(central_system: CentralSystem, charger_id: str, dropped: set[str]) -> bool:
    """The CSMS's command to this charger, if one waits for its answer, will get none: a
    fault dropped it when the charger received it. Until that moment the command is on its
    way, and afterwards only its answer timeout (a sleep on the clock) can end the wait."""
    pending = central_system.pending_commands.get(charger_id)
    return pending is None or pending in dropped


def agent_at_rest(agent: Agent, operations: Operations, central_system: CentralSystem) -> bool:
    """No incident in hand; or asleep for the time a model turn costs; or inside a tool
    that waits on the clock (a wait, an approval's timeout), or for a command's answer
    (command_at_rest() then says which kind). Waiting for the model is never rest: its
    reply comes in real time."""
    if agent.state in (State.IDLE, State.PAUSE):
        return True
    if agent.state == State.MODEL:
        return False
    return operations.asleep > 0 or central_system.commands_in_flight > 0


def script_at_rest(script: Level1, operations: Operations, central_system: CentralSystem) -> bool:
    """Every incident the script has in hand is inside a tool that waits on the clock or
    for a command's answer (command_at_rest() then says which kind). It has no other way
    to wait: an incident in hand that is doing neither is still at work."""
    return script.working <= operations.asleep + central_system.commands_in_flight


@dataclass
class Rest:
    """Everybody whose rest a run depends on. `at_rest` and `explain` go to
    VirtualRun.watch()."""

    time: ManualTime
    chargers: Sequence[VirtualCharger]
    central_system: CentralSystem
    engine: FaultEngine
    # Whoever works incidents with a model, with the operations its tools call.
    agents: list[tuple[Agent, Operations]] = field(default_factory=list)
    # The level-1 script, with the operations it calls.
    scripts: list[tuple[Level1, Operations]] = field(default_factory=list)

    def at_rest(self) -> bool:
        dropped, holding = self.engine.dropped, self.engine.holding
        registry = self.central_system.registry
        for charger in self.chargers:
            if not (
                link_at_rest(charger)
                and csms_agrees(charger, registry)
                and call_at_rest(charger, dropped[charger.id], holding[charger.id])
                and command_at_rest(self.central_system, charger.id, dropped[charger.id])
            ):
                return False
        return all(
            agent_at_rest(agent, operations, self.central_system)
            for agent, operations in self.agents
        ) and all(
            script_at_rest(script, operations, self.central_system)
            for script, operations in self.scripts
        )

    def waiting_for_a_model(self) -> bool:
        return any(agent.state == State.MODEL for agent, _ in self.agents)

    def explain(self) -> str:
        """Who is not at rest, and why: one line each."""
        dropped: Mapping[str, set[str]] = self.engine.dropped
        registry = self.central_system.registry
        lines = [
            f"{self.time.sleeper_count} sleeps pending, next at {self.time.next_deadline}; "
            f"{self.central_system.commands_in_flight} command(s) in flight"
        ]
        for charger in self.chargers:
            reasons = []
            if not link_at_rest(charger):
                reasons.append(f"link {charger.link_state.value}")
            if not csms_agrees(charger, registry):
                reasons.append(f"connected={charger.connected}, the CSMS says otherwise")
            if not call_at_rest(charger, dropped[charger.id], self.engine.holding[charger.id]):
                reasons.append(f"its CALL {charger.pending_call} waits for an answer")
            if not command_at_rest(self.central_system, charger.id, dropped[charger.id]):
                command = self.central_system.pending_commands.get(charger.id)
                reasons.append(f"the CSMS's command {command} waits for its answer")
            if reasons:
                lines.append(f"  {charger.id}: {'; '.join(reasons)}")
        for agent, operations in self.agents:
            if not agent_at_rest(agent, operations, self.central_system):
                lines.append(
                    f"  {operations.actor}: {agent.state.value}, {operations.asleep} wait(s) "
                    "on the clock"
                )
        for script, operations in self.scripts:
            if not script_at_rest(script, operations, self.central_system):
                lines.append(
                    f"  {operations.actor}: {script.working} incident(s) in hand, "
                    f"{operations.asleep} wait(s) on the clock"
                )
        return "\n".join(lines)
