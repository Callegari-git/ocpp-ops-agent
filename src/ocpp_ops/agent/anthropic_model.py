"""Claude as the agent's model, through the official Anthropic SDK (2.x).

One request per turn (Messages API, no streaming: replies are short). Choices, each checked
against the docs on 2026-12-01:
- The API key comes from OCPP_OPS_ANTHROPIC_KEY and is passed to the client explicitly.
  ANTHROPIC_API_KEY is never read here: on a developer's machine that variable switches
  other tools to API billing.
- No `thinking` field: both models think by default (adaptive). No `tool_choice` either:
  forcing a tool is rejected by Claude Sonnet 5.5, and the prompt asks for tools anyway.
- `output_config.effort` is set explicitly, the same for both models (their defaults
  differ: medium on Haiku 5.5, high on Sonnet 5.5), so a comparison is like for like.
- Prompt caching: one breakpoint at the end of the system prompt (tools and system are the
  same for every request of a run), plus the top-level automatic one for the conversation
  as it grows. Nothing in the prefix changes between requests.
- No fallback model: a refusal is reported as one, and the loop hands the incident over.
"""

import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

import anthropic

from ocpp_ops.agent.model import ModelError, ModelTurn, Stop, ToolCall, ToolSpec, Usage
from ocpp_ops.agent.prices import PRICES, cost_usd

KEY_VARIABLE = "OCPP_OPS_ANTHROPIC_KEY"
MODELS = tuple(PRICES)
EFFORT = "medium"
# Replies are a few sentences and a few tool calls; reasoning counts in it too.
MAX_TOKENS = 8000
_STOPS = {"tool_use": Stop.TOOL_USE, "end_turn": Stop.END_TURN, "refusal": Stop.REFUSAL}


class MissingKeyError(Exception):
    """No API key where this project looks for one."""


def key_from_environment(environ: Mapping[str, str] | None = None) -> str:
    """The key in OCPP_OPS_ANTHROPIC_KEY. Nothing else is looked at."""
    key = (os.environ if environ is None else environ).get(KEY_VARIABLE, "").strip()
    if not key:
        raise MissingKeyError(
            f"a real model needs an Anthropic API key in the environment variable "
            f"{KEY_VARIABLE} (ANTHROPIC_API_KEY is not read, on purpose)"
        )
    return key


class AnthropicModel:
    def __init__(
        self,
        model: str,
        api_key: str,
        effort: str = EFFORT,
        max_tokens: int = MAX_TOKENS,
        client: Any = None,
        max_retries: int | None = None,
    ) -> None:
        """`client`: an AsyncAnthropic, or a stand-in for tests; built from `api_key` if
        not given. `max_retries`: how many times the SDK retries a request that failed on
        a rate limit, an overload or the connection; None keeps its default (2). The
        evaluation campaign asks for more: its runs call the API in parallel."""
        if model not in PRICES:
            raise ValueError(f"no model {model!r} here: one of {', '.join(MODELS)}")
        self.name = model
        self.effort = effort
        self._max_tokens = max_tokens
        retries = {} if max_retries is None else {"max_retries": max_retries}
        self._api_key = api_key
        self._client = client or anthropic.AsyncAnthropic(api_key=api_key, **retries)

    async def turn(
        self, system: str, tools: Sequence[ToolSpec], messages: Sequence[Mapping[str, Any]]
    ) -> ModelTurn:
        cached = {"type": "ephemeral"}
        try:
            response = await self._client.messages.create(
                model=self.name,
                max_tokens=self._max_tokens,
                system=[{"type": "text", "text": system, "cache_control": cached}],
                tools=[
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "input_schema": dict(tool.input_schema),
                    }
                    for tool in tools
                ],
                messages=list(messages),
                cache_control=cached,
                output_config={"effort": self.effort},
            )
        except anthropic.APIError as error:
            # The SDK has already retried what can be retried (rate limits, 5xx, network).
            # The message goes to the transcript, the incident log, run.json and
            # campaign.json: never the key, even if an error were ever to quote it.
            message = without_key(f"{type(error).__name__}: {error}", self._api_key)
            raise ModelError(
                message, transient=is_transient(error), account=is_account(error)
            ) from error
        return _turn(response)

    def cost_usd(self, usage: Usage) -> float:
        return cost_usd(self.name, usage)


def is_transient(error: anthropic.APIError) -> bool:
    """Is this failure the API's own, of the kind that passes: no connection or no answer
    in time, a rate limit (429), a request timeout (408), any server error (5xx, 529
    "overloaded" included)? Any other status is about the account (is_account) or about
    the request itself (400 invalid or too long, 404, 413, 422...): ours to fix, not to
    try again."""
    if is_account(error):
        return False
    if isinstance(error, anthropic.APIConnectionError):  # APITimeoutError is one
        return True
    if isinstance(error, anthropic.APIStatusError):
        return error.status_code in (408, 429) or error.status_code >= 500
    return False


# The account, not the request (anthropic 2.16, `_exceptions.py` and `types/shared/`):
# a key that is wrong or revoked (401), billing (402), a permission the account lacks
# (403), by status or by the body's `error.type`; a spend limit, by the stable
# `error.details.error_code` the SDK reads.
_ACCOUNT_STATUSES = frozenset({401, 402, 403})
_ACCOUNT_TYPES = frozenset({"authentication_error", "billing_error", "permission_error"})
_SPEND_LIMITS = frozenset({"enforced_spend_limit_reached", "contract_spend_limit_reached"})
# An exhausted credit balance comes as a plain 400 invalid_request_error with no code:
# "Your credit balance is too low to access the Anthropic API...". Only that exact
# phrase, with that status and type, is taken for it: an invalid request stays ours.
_NO_CREDIT = "credit balance is too low"


def is_account(error: anthropic.APIError) -> bool:
    """Is this failure about the account rather than the request: no credit left, a key
    that is wrong or revoked, a permission refused, a spend limit reached? It says
    nothing about the agent, and the same request will succeed once the account is put
    right (by a person: retrying now would give the same)."""
    if not isinstance(error, anthropic.APIStatusError):
        return False
    if error.status_code in _ACCOUNT_STATUSES or error.type in _ACCOUNT_TYPES:
        return True
    if error.error_code in _SPEND_LIMITS:
        return True
    return (
        error.status_code == 400
        and error.type == "invalid_request_error"
        and _NO_CREDIT in (error.api_message or "").lower()
    )


# What an Anthropic API key looks like, should one turn up in a text we keep.
_KEY_PATTERN = re.compile(r"sk-ant-[A-Za-z0-9_-]+")


def without_key(text: str, api_key: str = "") -> str:
    """`text` with the key (and anything shaped like one) replaced by "[key]"."""
    if api_key:
        text = text.replace(api_key, "[key]")
    return _KEY_PATTERN.sub("[key]", text)


def _turn(response: Any) -> ModelTurn:
    blocks = list(response.content)
    text = "".join(block.text for block in blocks if block.type == "text")
    calls = [
        ToolCall(block.id, block.name, dict(block.input))
        for block in blocks
        if block.type == "tool_use"
    ]
    used = response.usage
    usage = Usage(
        input_tokens=used.input_tokens,
        cache_write_tokens=used.cache_creation_input_tokens or 0,
        cache_read_tokens=used.cache_read_input_tokens or 0,
        output_tokens=used.output_tokens,
    )
    # The blocks themselves go back in the conversation, unchanged (reasoning included).
    reason = response.stop_reason or ""
    return ModelTurn(blocks, text, calls, _STOPS.get(reason, Stop.OTHER), usage, reason)
