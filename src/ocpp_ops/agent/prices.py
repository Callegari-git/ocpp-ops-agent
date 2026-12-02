"""What a request costs, per model: Anthropic's list prices in US dollars per million tokens.

Checked on 2026-12-01 against https://platform.claude.com/docs/en/about-claude/pricing .
A results table says which prices it used: update this file and that date together.
"""

from dataclasses import dataclass

from ocpp_ops.agent.model import Usage

PRICES_CHECKED = "2026-12-01"


@dataclass(frozen=True)
class Price:
    input: float  # tokens read at full price
    output: float
    cache_write: float  # 5-minute cache entries, the only kind the agent writes
    cache_read: float
    # A request whose prompt (all its input tokens, cache reads and writes included) is
    # over this many tokens pays `long_prompt_factor` times every price above.
    long_prompt_over: int | None = None
    long_prompt_factor: float = 1.0


PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(
        input=0.10,
        output=0.50,
        cache_write=0.125,
        cache_read=0.01,
        long_prompt_over=100_000,
        long_prompt_factor=5.0,
    ),
    "claude-sonnet-5-5": Price(input=2.00, output=10.00, cache_write=2.50, cache_read=0.10),
}


def cost_usd(model: str, usage: Usage) -> float:
    """The cost of ONE request: the long-prompt tier is decided request by request."""
    price = PRICES[model]
    dollars = (
        usage.input_tokens * price.input
        + usage.cache_write_tokens * price.cache_write
        + usage.cache_read_tokens * price.cache_read
        + usage.output_tokens * price.output
    ) / 1_000_000
    long = price.long_prompt_over is not None and usage.prompt_tokens > price.long_prompt_over
    return dollars * (price.long_prompt_factor if long else 1.0)
