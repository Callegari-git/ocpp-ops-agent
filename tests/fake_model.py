"""A scripted model for tests: it replays the tool calls it was given, turn by turn, and
remembers everything it was sent. CI never calls a real model.

A step is one turn of the "model":
- a list of (tool name, arguments): the tools it calls in that turn;
- a string: it answers in words and calls nothing;
- Stop.REFUSAL: it declines;
- an exception: the call fails.
"$INCIDENT" in an argument is replaced by the incident id of the hand-over message.
"""

import copy
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from ground_truth_guard import strings
from ocpp_ops.agent.model import ModelError, ModelTurn, Stop, ToolCall, ToolSpec, Usage

Step = list[tuple[str, dict[str, Any]]] | str | Stop | Exception


class ScriptedModel:
    name = "scripted"

    def __init__(
        self,
        *steps: Step,
        output_tokens: int = 50,
        repeat_last: bool = False,
        cached: bool = False,
    ) -> None:
        """`repeat_last`: when the script runs out, play its last step again (for the
        tests of the limits). Otherwise running out is a test error. `cached`: the whole
        prompt of every request is reported as read from the cache."""
        self._steps = list(steps)
        self._output_tokens = output_tokens
        self._repeat_last = repeat_last
        self._cached = cached
        self._played = 0
        self.requests: list[dict[str, Any]] = []

    async def turn(
        self, system: str, tools: Sequence[ToolSpec], messages: Sequence[Mapping[str, Any]]
    ) -> ModelTurn:
        self.requests.append(
            {
                "system": system,
                "tools": [(tool.name, tool.description, dict(tool.input_schema)) for tool in tools],
                "messages": copy.deepcopy(list(messages)),
            }
        )
        step = self._next()
        if isinstance(step, Exception):
            raise step
        prompt = _tokens(system, tools, messages)
        usage = Usage(
            input_tokens=0 if self._cached else prompt,
            cache_read_tokens=prompt if self._cached else 0,
            output_tokens=self._output_tokens,
        )
        if step == Stop.REFUSAL:
            return ModelTurn([], "", (), Stop.REFUSAL, usage)
        if isinstance(step, str):
            return ModelTurn([{"type": "text", "text": step}], step, (), Stop.END_TURN, usage)
        incident_id = _incident_id(messages)
        calls = [
            ToolCall(f"call-{self._played}-{n}", name, _fill(arguments, incident_id))
            for n, (name, arguments) in enumerate(step)
        ]
        content = [
            {"type": "tool_use", "id": call.id, "name": call.name, "input": dict(call.arguments)}
            for call in calls
        ]
        return ModelTurn(content, "", calls, Stop.TOOL_USE, usage)

    def cost_usd(self, usage: Usage) -> float:
        return usage.total_tokens / 1_000_000  # a made-up price: $1 per million tokens

    def _next(self) -> Step:
        if self._played < len(self._steps):
            step = self._steps[self._played]
        elif self._repeat_last:
            step = self._steps[-1]
        else:
            raise AssertionError(
                f"the script has {len(self._steps)} steps and a turn more was asked"
            )
        self._played += 1
        return step

    # --- What a test looks at ---

    @property
    def turns(self) -> int:
        return len(self.requests)

    def results(self, turn: int) -> list[dict[str, Any]]:
        """The tool results the model was sent after its turn number `turn` (1, 2, ...)."""
        message = self.requests[turn]["messages"][-1]
        assert message["role"] == "user", message
        return [json.loads(block["content"].rsplit("\n", 1)[0]) for block in message["content"]]

    def everything_it_was_sent(self) -> str:
        """As text: the system prompt, the tools, every message. The strings themselves,
        one per line, not their JSON form: a guard looks for whole words, and in JSON a
        word after an escaped newline is glued to the escape's letter."""
        return "\n".join(strings(json.loads(json.dumps(self.requests, default=str))))


def _tokens(system: str, tools: Sequence[ToolSpec], messages: Sequence[Mapping[str, Any]]) -> int:
    """A stand-in for the provider's count: about 3 characters per token."""
    described = [(tool.name, tool.description, dict(tool.input_schema)) for tool in tools]
    return len(json.dumps([system, described, list(messages)], default=str)) // 3


def _incident_id(messages: Sequence[Mapping[str, Any]]) -> str:
    found = re.search(r"INC-\d+", str(messages[0]["content"]))
    assert found, "no incident id in the hand-over"
    return found.group(0)


def _fill(arguments: Mapping[str, Any], incident_id: str) -> dict[str, Any]:
    return {key: incident_id if value == "$INCIDENT" else value for key, value in arguments.items()}


def error(
    message: str = "connection reset", transient: bool = False, account: bool = False
) -> ModelError:
    """A model request that failed. `transient`: for a reason that passes; `account`: the
    API refused the account (see ModelError)."""
    return ModelError(message, transient, account)
