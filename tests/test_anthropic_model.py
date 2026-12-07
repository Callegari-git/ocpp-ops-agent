"""The Anthropic client of the agent, without the network: what it sends, how it reads a
reply, what a request costs, and where the API key comes from. No real call anywhere."""

from types import SimpleNamespace
from typing import Any, cast

import anthropic
import pytest
from anthropic.types import Message

from ocpp_ops.agent.anthropic_model import (
    KEY_VARIABLE,
    MODELS,
    AnthropicModel,
    MissingKeyError,
    is_account,
    is_transient,
    key_from_environment,
    without_key,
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


def _status(
    error_class: type[anthropic.APIStatusError], status: int, body: object | None = None
) -> anthropic.APIError:
    """The SDK's own exception for an HTTP status, as it raises it once its retries are
    used up. The response is a stand-in with just what the exception reads; `body`: the
    decoded JSON of the answer, from which the SDK reads `type`, `api_message` and
    `error_code`."""
    response = SimpleNamespace(status_code=status, request=None, headers={})
    return error_class(f"HTTP {status}", response=cast(Any, response), body=body)


def _body(kind: str, message: str, code: str | None = None) -> dict[str, Any]:
    """An error answer of the API, as it is documented."""
    error: dict[str, Any] = {"type": kind, "message": message}
    if code is not None:
        error["details"] = {"error_code": code}
    return {"type": "error", "error": error}


NO_CREDIT = (
    "Your credit balance is too low to access the Anthropic API. "
    "Please go to Plans & Billing to upgrade or purchase credits."
)


_REQUEST = cast(Any, None)  # the exceptions only keep it
# Failures of the API that pass: the same request may succeed later. Not scored.
PASSING = [
    _status(anthropic.RateLimitError, 429),
    _status(anthropic.RequestTimeoutError, 408),
    _status(anthropic.InternalServerError, 500),
    _status(anthropic.InternalServerError, 502),  # the class of any 5xx without its own
    _status(anthropic.ServiceUnavailableError, 503),
    _status(anthropic.GatewayTimeoutError, 504),
    _status(anthropic.OverloadedError, 529),
    anthropic.APIConnectionError(request=_REQUEST),
    anthropic.APITimeoutError(request=_REQUEST),
]
# The API refuses the account, not the request: not scored, and no model run after it.
ACCOUNT = [
    _status(anthropic.BadRequestError, 400, _body("invalid_request_error", NO_CREDIT)),
    _status(anthropic.AuthenticationError, 401, _body("authentication_error", "invalid x-api-key")),
    _status(anthropic.AuthenticationError, 401),  # no body: the status alone says it
    _status(anthropic.PaymentRequiredError, 402),
    _status(anthropic.PermissionDeniedError, 403, _body("permission_error", "not allowed")),
    _status(anthropic.PermissionDeniedError, 403),
    _status(anthropic.BadRequestError, 400, _body("billing_error", "billing problem")),
    _status(
        anthropic.BadRequestError,
        400,
        _body("invalid_request_error", "limit reached", "enforced_spend_limit_reached"),
    ),
]
# The API refuses the request for what it is: a failure of ours, which stays scored.
OURS = [
    _status(anthropic.BadRequestError, 400),  # invalid request, context too long
    _status(anthropic.BadRequestError, 400, _body("invalid_request_error", "prompt is too long")),
    # Words about money or keys in an ordinary invalid request are not an account failure:
    # only the exact phrase, with a 400 invalid_request_error, is.
    _status(anthropic.BadRequestError, 400, _body("invalid_request_error", "credit: bad field")),
    _status(anthropic.BadRequestError, 400, _body("invalid_request_error", "invalid api key name")),
    _status(anthropic.NotFoundError, 404, _body("not_found_error", NO_CREDIT)),
    _status(anthropic.NotFoundError, 404),
    _status(anthropic.ConflictError, 409),
    _status(anthropic.ContentTooLargeError, 413),
    _status(anthropic.UnprocessableEntityError, 422),
    _status(anthropic.APIStatusError, 418),  # a 4xx the SDK has no class for
    anthropic.APIResponseValidationError(
        cast(Any, SimpleNamespace(status_code=200, request=None, headers={})), body=None
    ),
]


def _named(error: anthropic.APIError) -> str:
    status = getattr(error, "status_code", None)
    return type(error).__name__ + (f"-{status}" if status else "")


@pytest.mark.parametrize("failure", PASSING, ids=_named)
async def test_a_passing_failure_of_the_api_is_a_transient_model_error(
    failure: anthropic.APIError,
) -> None:
    """A rate limit, a timeout, a server error (529 "overloaded" included), no connection."""
    assert is_transient(failure)
    model = AnthropicModel(HAIKU, "key", client=_Client(failure))
    with pytest.raises(ModelError, match=type(failure).__name__) as raised:
        await model.turn("s", TOOLS, MESSAGES)
    assert raised.value.transient


@pytest.mark.parametrize("failure", OURS, ids=_named)
async def test_a_request_the_api_refuses_is_not_transient(failure: anthropic.APIError) -> None:
    """A 4xx about the request itself, or an answer the SDK cannot read: trying again
    would give the same."""
    assert not is_transient(failure) and not is_account(failure)
    model = AnthropicModel(HAIKU, "key", client=_Client(failure))
    with pytest.raises(ModelError, match=type(failure).__name__) as raised:
        await model.turn("s", TOOLS, MESSAGES)
    assert not raised.value.transient and not raised.value.account


@pytest.mark.parametrize("failure", ACCOUNT, ids=_named)
async def test_an_account_the_api_refuses_is_an_account_failure(
    failure: anthropic.APIError,
) -> None:
    """No credit left, a wrong or revoked key, a permission, a spend limit: neither the
    API's passing failure nor ours. A person must put the account right."""
    assert is_account(failure) and not is_transient(failure)
    model = AnthropicModel(HAIKU, "key", client=_Client(failure))
    with pytest.raises(ModelError, match=type(failure).__name__) as raised:
        await model.turn("s", TOOLS, MESSAGES)
    assert raised.value.account and not raised.value.transient


def test_passing_failures_are_not_account_failures() -> None:
    assert not any(is_account(failure) for failure in PASSING)


async def test_the_key_never_reaches_the_message_of_a_model_error() -> None:
    key = "sk-ant-api03-secret_key-123"
    # The SDK's message quotes the answer's body ("Error code: 401 - {...}").
    response = cast(Any, SimpleNamespace(status_code=401, request=None, headers={}))
    body = _body("authentication_error", f"invalid x-api-key {key}")
    failure = anthropic.AuthenticationError(
        f"Error code: 401 - {body}", response=response, body=body
    )
    model = AnthropicModel(HAIKU, key, client=_Client(failure))
    with pytest.raises(ModelError) as raised:
        await model.turn("s", TOOLS, MESSAGES)
    assert key not in str(raised.value) and "[key]" in str(raised.value)
    # Anything shaped like a key goes too, even another one.
    assert without_key("x sk-ant-other-KEY_9 y") == "x [key] y"


def test_a_model_error_is_one_kind_at_most() -> None:
    with pytest.raises(ValueError):
        ModelError("both", transient=True, account=True)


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
