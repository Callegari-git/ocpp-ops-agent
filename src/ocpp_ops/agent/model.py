"""The model, as the agent loop sees it: one call per turn, whichever model answers.

The loop builds the conversation in the Messages API's shape (a list of user and assistant
messages) and hands it to a ModelClient. The real one calls Claude (anthropic_model.py);
tests use a scripted one that replays tool calls, so CI never calls a model.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol


@dataclass(frozen=True)
class ToolSpec:
    """A tool as the model is told about it."""

    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Mapping[str, Any]


# What a token weighs in an incident's token limit: roughly its price relative to a token
# of plain input. One set of weights for every model, so that the limit means the same
# thing on each: a cache write costs 1.25 x input on both models, a cache read 0.1 x on
# Haiku 5.5 and 0.05 x on Sonnet 5.5 (prices.py; a test checks the weight is never below
# the real ratio). Output counts 1, like input, although it is priced 5 x: the limit bounds
# the size of the work, the cost is computed apart, from the real prices.
CACHE_READ_WEIGHT = 0.1
CACHE_WRITE_WEIGHT = 1.25


@dataclass(frozen=True)
class Usage:
    """Tokens of one request, or of several added up."""

    input_tokens: int = 0  # read at full price (not from the cache)
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        """Everything the model read: what the request carried, cached or not."""
        return self.input_tokens + self.cache_write_tokens + self.cache_read_tokens

    @property
    def total_tokens(self) -> int:
        """The raw count: all input, cached or not, plus output."""
        return self.prompt_tokens + self.output_tokens

    @property
    def billed_tokens(self) -> int:
        """What an incident's token limit counts: tokens at their billed weight. A long
        conversation re-reads its own start from the cache at every turn; counted in
        full, those reads would stop an incident that has cost almost nothing."""
        cached = (
            self.cache_write_tokens * CACHE_WRITE_WEIGHT
            + self.cache_read_tokens * CACHE_READ_WEIGHT
        )
        return self.input_tokens + self.output_tokens + round(cached)

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.input_tokens + other.input_tokens,
            self.cache_write_tokens + other.cache_write_tokens,
            self.cache_read_tokens + other.cache_read_tokens,
            self.output_tokens + other.output_tokens,
        )


class Stop(StrEnum):
    """Why the model stopped."""

    TOOL_USE = "tool_use"  # it wants tools run
    END_TURN = "end_turn"  # it said what it had to say
    REFUSAL = "refusal"  # it declined to answer
    OTHER = "other"  # cut short (output limit, context limit, a pause)


@dataclass(frozen=True)
class ModelTurn:
    """One reply of the model."""

    # The reply's content blocks exactly as the model returned them. They go back in the
    # conversation unchanged, reasoning blocks included: the API checks that earlier turns
    # were not edited.
    content: Sequence[Any]
    text: str  # its visible text
    tool_calls: Sequence[ToolCall]
    stop: Stop
    usage: Usage
    stop_reason: str = ""  # the provider's own word for it (e.g. "max_tokens"), if any


class ModelError(Exception):
    """The model could not be reached or answered with an error, after the client's own
    retries.

    Three kinds:
    - `transient`: the failure is the API's, and the same request may well succeed later
      (a rate limit, an overload, a server error, the connection, a timeout).
    - `account`: the API refuses the account, not the request (no credit left, a key that
      is wrong or revoked, a permission refused): a person must put it right, and it says
      nothing about the agent.
    - neither: the API refuses the request itself (invalid, too long...): a failure of
      ours, which trying again would not change."""

    def __init__(self, message: str, transient: bool = False, account: bool = False) -> None:
        super().__init__(message)
        if transient and account:
            raise ValueError("a model error is transient or about the account, not both")
        self.transient = transient
        self.account = account


class ModelClient(Protocol):
    name: str  # the model id, e.g. "claude-haiku-5-5": in the incident log and the results

    async def turn(
        self, system: str, tools: Sequence[ToolSpec], messages: Sequence[Mapping[str, Any]]
    ) -> ModelTurn:
        """One request. Raises ModelError."""
        ...

    def cost_usd(self, usage: Usage) -> float:
        """What one request with this usage costs."""
        ...
