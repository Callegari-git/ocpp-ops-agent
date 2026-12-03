"""The Anthropic client of the agent, without the network: what it sends, how it reads a
reply, what a request costs, and where the API key comes from. No real call anywhere."""

from typing import Any

import anthropic
import pytest
from anthropic.types import Message

from ocpp_ops.agent.anthropic_model import (
    KEY_VARIABLE,
    MODELS,
    AnthropicModel,
    MissingKeyError,
    key_from_environment,
)
from ocpp_ops.agent.model import (
    CACHE_READ_WEIGHT,
    CACHE_WRITE_WEIGHT,
    ModelError,
    Stop,
    ToolSpec,
    Usage,
)
from ocpp_ops.agent.prices import PRICES, cost_usd

HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-5"
TOOLS = [ToolSpec("get_charger", "One charger.", {"type": "object", "properties": {}})]
MESSAGES = [{"role": "user", "content": "Incident INC-0001, opened by monitoring."}]


def _reply(stop_reason: str = "tool_use", **usage: int) -> Message:
    return Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": HAIKU,
            "content": [
                {"type": "thinking", "thinking": "", "signature": "sig-abc"},
                {"type": "text", "text": "Reading the charger first."},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "get_charger",
                    "input": {"incident_id": "INC-0001", "charger_id": "CP_1"},
                },
            ],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 120, "output_tokens": 40, **usage},
        }
    )


class _Client:
    """Stands in for AsyncAnthropic: records the request, returns a canned reply."""

    def __init__(self, reply: Message | Exception) -> None:
        self.reply = reply
        self.sent: list[dict[str, Any]] = []
        self.messages = self

    async def create(self, **request: Any) -> Message:
        self.sent.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


# --- The request --------------------------------------------------------------------------


@pytest.mark.parametrize("model", [HAIKU, SONNET])
async def test_what_a_request_carries(model: str) -> None:
    client = _Client(_reply())
    await AnthropicModel(model, "key", client=client).turn("The system prompt.", TOOLS, MESSAGES)
    [request] = client.sent

    assert request == {
        "model": model,
        "max_tokens": 8000,
        # A cache breakpoint at the end of the system prompt, and the automatic one for the
        # conversation as it grows.
        "system": [
            {"type": "text", "text": "The system prompt.", "cache_control": {"type": "ephemeral"}}
        ],
        "tools": [
            {
                "name": "get_charger",
                "description": "One charger.",
                "input_schema": {"type": "object", "properties": {}},
            }
        ],
        "messages": MESSAGES,
        "cache_control": {"type": "ephemeral"},
        "output_config": {"effort": "medium"},  # the same on both models
    }
    # Left to their defaults: thinking is on by itself, and forcing a tool is rejected by
    # Claude Sonnet 5.5. No fallback model either.
    assert not {"thinking", "tool_choice", "fallbacks", "betas"} & set(request)


def test_only_the_two_models_of_the_evaluation() -> None:
    assert MODELS == (HAIKU, SONNET)
    with pytest.raises(ValueError, match="no model 'claude-opus-5-5' here"):
        AnthropicModel("claude-opus-5-5", "key", client=_Client(_reply()))


# --- The reply ----------------------------------------------------------------------------


async def test_a_reply_is_read_and_its_blocks_kept_as_they_came() -> None:
    reply = _reply(cache_creation_input_tokens=3000, cache_read_input_tokens=7000)
    turn = await AnthropicModel(HAIKU, "key", client=_Client(reply)).turn("s", TOOLS, MESSAGES)

    assert turn.text == "Reading the charger first."
    [call] = turn.tool_calls
    assert (call.id, call.name) == ("toolu_1", "get_charger")
    assert call.arguments == {"incident_id": "INC-0001", "charger_id": "CP_1"}
    assert turn.stop == Stop.TOOL_USE
    assert turn.usage == Usage(120, 3000, 7000, 40)
    assert (turn.usage.prompt_tokens, turn.usage.total_tokens) == (10_120, 10_160)
    # Toward the token limit: 120 + 40 at 1, 3000 written at 1.25, 7000 read at 0.1.
    assert turn.usage.billed_tokens == 160 + 3750 + 700
    # The very objects the SDK returned, the reasoning block and its signature included:
    # they go back in the conversation unchanged.
    assert list(turn.content) == list(reply.content)
    assert turn.content[0].type == "thinking" and turn.content[0].signature == "sig-abc"


@pytest.mark.parametrize(
    ("stop_reason", "stop"),
    [
        ("end_turn", Stop.END_TURN),
        ("refusal", Stop.REFUSAL),
        ("max_tokens", Stop.OTHER),
        ("pause_turn", Stop.OTHER),
        ("model_context_window_exceeded", Stop.OTHER),
    ],
)
async def test_why_it_stopped(stop_reason: str, stop: Stop) -> None:
    client = _Client(_reply(stop_reason))
    assert (
        await AnthropicModel(HAIKU, "key", client=client).turn("s", TOOLS, MESSAGES)
    ).stop == stop


async def test_an_api_error_becomes_a_model_error() -> None:
    class Overloaded(anthropic.APIError):
        def __init__(self) -> None:
            Exception.__init__(self, "overloaded, try later")

    model = AnthropicModel(SONNET, "key", client=_Client(Overloaded()))
    with pytest.raises(ModelError, match="Overloaded: overloaded, try later"):
        await model.turn("s", TOOLS, MESSAGES)


# --- Cost ---------------------------------------------------------------------------------


def test_what_a_request_costs() -> None:
    usage = Usage(
        input_tokens=1000, cache_write_tokens=2000, cache_read_tokens=10_000, output_tokens=500
    )
    # Haiku: 1000 x 0.10 + 2000 x 0.125 + 10000 x 0.01 + 500 x 0.50, per million.
    assert cost_usd(HAIKU, usage) == pytest.approx((100 + 250 + 100 + 250) / 1e6)
    # Sonnet: 1000 x 2 + 2000 x 2.50 + 10000 x 0.10 + 500 x 10, per million.
    assert cost_usd(SONNET, usage) == pytest.approx((2000 + 5000 + 1000 + 5000) / 1e6)
    assert AnthropicModel(SONNET, "key", client=_Client(_reply())).cost_usd(usage) == cost_usd(
        SONNET, usage
    )


def test_the_token_limit_s_weights_against_the_price_ratios() -> None:
    """One set of weights for both models: exact for a cache write, and for a cache read
    never below what it really costs (Haiku 0.1 x input, Sonnet 0.05 x)."""
    for model in (HAIKU, SONNET):
        price = PRICES[model]
        assert price.cache_write / price.input == pytest.approx(CACHE_WRITE_WEIGHT)
        assert price.cache_read / price.input <= CACHE_READ_WEIGHT + 1e-9
    assert PRICES[HAIKU].cache_read / PRICES[HAIKU].input == pytest.approx(CACHE_READ_WEIGHT)
    assert PRICES[SONNET].cache_read / PRICES[SONNET].input == pytest.approx(0.05)


def test_haiku_s_long_prompt_tier_is_per_request_and_counts_cached_tokens() -> None:
    under = Usage(input_tokens=10_000, cache_read_tokens=90_000, output_tokens=100)
    over = Usage(input_tokens=10_001, cache_read_tokens=90_000, output_tokens=100)
    assert under.prompt_tokens == PRICES[HAIKU].long_prompt_over == 100_000
    base = (10_001 * 0.10 + 90_000 * 0.01 + 100 * 0.50) / 1e6
    assert cost_usd(HAIKU, over) == pytest.approx(5 * base)
    assert cost_usd(HAIKU, under) < base  # exactly 100,000: the normal prices
    # Sonnet 5.5 has no such tier.
    assert cost_usd(SONNET, over) == pytest.approx((10_001 * 2 + 90_000 * 0.10 + 100 * 10) / 1e6)


# --- The API key --------------------------------------------------------------------------


def test_the_key_comes_from_our_own_variable_and_nowhere_else() -> None:
    assert key_from_environment({KEY_VARIABLE: " sk-ours \n"}) == "sk-ours"
    for environ in ({}, {KEY_VARIABLE: "  "}, {"ANTHROPIC_API_KEY": "sk-theirs"}):
        with pytest.raises(MissingKeyError, match="OCPP_OPS_ANTHROPIC_KEY"):
            key_from_environment(environ)


def test_the_key_is_passed_explicitly_to_the_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even with ANTHROPIC_API_KEY set in the environment, the client holds ours."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-theirs")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    model = AnthropicModel(HAIKU, "sk-ours")  # a real client object; no request is made
    assert model._client.api_key == "sk-ours"


def test_retries_are_the_sdk_s_unless_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request that fails on a rate limit, an overload or the connection is retried by
    the SDK. Its default stays, unless a caller asks for more (the evaluation campaign)."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    default = AnthropicModel(HAIKU, "sk-ours")  # real client objects; no request is made
    patient = AnthropicModel(HAIKU, "sk-ours", max_retries=5)
    assert default._client.max_retries == anthropic.DEFAULT_MAX_RETRIES == 2
    assert patient._client.max_retries == 5
