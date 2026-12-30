"""Cost estimation for understanding models (Task 7 cascade)."""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_TOKENIZER_UPLIFT = 1.30


@dataclass(frozen=True, slots=True)
class ModelPrice:
    input_per_million_usd: float
    output_per_million_usd: float
    source: str


MODEL_PRICES: dict[str, ModelPrice] = {
    "claude-haiku-5.5": ModelPrice(0.10, 0.50, "Task 7 pricing note S-033"),
    "claude-sonnet-5.6": ModelPrice(2.00, 10.00, "Task 7 pricing note S-032"),
    "gpt-6-luna": ModelPrice(0.10, 0.50, "Task 7 provider parity note S-047"),
    "zai.glm-4.7-flash": ModelPrice(0.07, 0.40, "AWS Bedrock Mantle catalog"),
}


def get_model_price(model: str) -> ModelPrice | None:
    normalized = model.strip().casefold()
    if normalized in MODEL_PRICES:
        return MODEL_PRICES[normalized]
    for name, price in MODEL_PRICES.items():
        if name in normalized or normalized in name:
            return price
    return None


def estimate_cost_usd(
    input_tokens: int,
    output_tokens: int,
    model: str,
    *,
    tokenizer_uplift: float = 1.0,
) -> float:
    """Estimate USD cost from token usage.

    Use tokenizer_uplift=1.30 for Claude 4.7+ tokenizer uplift.
    """
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("Token counts cannot be negative")
    if tokenizer_uplift <= 0:
        raise ValueError("tokenizer_uplift must be positive")
    price = get_model_price(model)
    if price is None:
        return 0.0
    input_cost = (
        input_tokens * tokenizer_uplift / 1_000_000 * price.input_per_million_usd
    )
    output_cost = (
        output_tokens * tokenizer_uplift / 1_000_000 * price.output_per_million_usd
    )
    return round(input_cost + output_cost, 8)


def estimate_extraction_cost_per_1000(
    *,
    input_tokens: int = 1500,
    output_tokens: int = 400,
    model: str = "claude-haiku-5.5",
    tokenizer_uplift: float = 1.0,
) -> float:
    return round(
        estimate_cost_usd(
            input_tokens,
            output_tokens,
            model,
            tokenizer_uplift=tokenizer_uplift,
        )
        * 1000,
        4,
    )
