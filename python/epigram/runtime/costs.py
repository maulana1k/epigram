"""Cost arithmetic. Prices are per million tokens from `[models.X]` (decision D16)."""

from __future__ import annotations

from collections.abc import Sequence

from epigram.config import ModelConfig
from epigram.models.base import cost_usd, worst_case_usd
from epigram.types import Usage

__all__ = ["chain_worst_usd", "cost_usd", "projected_input_usd", "usage_cost"]


def projected_input_usd(cfg: ModelConfig, tokens_in: int) -> float:
    """Pre-flight cost of the estimated input alone (kept for callers of `BudgetStore.check`)."""
    return tokens_in * (cfg.price_in_per_mtok or 0.0) / 1_000_000


def chain_worst_usd(cfgs: Sequence[ModelConfig], tokens_in: int, max_tokens: int | None, cap: int) -> float:
    """What the budget reserves before a call (decision R5): the highest worst case over the fallback chain, as any model
    of it may serve the call. `max_tokens` None: each model's own `max_tokens`, capped at `cap`."""
    return max(
        (worst_case_usd(c, tokens_in, min(c.max_tokens, cap) if max_tokens is None else max_tokens) for c in cfgs),
        default=0.0,
    )


def cut_off_usage(cfg: ModelConfig, tokens_in: int) -> Usage:
    """What a call that was cancelled while the model worked on it is charged for, as the provider may bill it: the
    input estimate, and with a per-unit price the most units one call can bill. The output so far is not known."""
    units = cfg.max_units_per_call if cfg.price_per_unit is not None else 0.0
    return Usage(tokens_in=tokens_in, tokens_out=0, estimated=True, units=units)


def usage_cost(cfg: ModelConfig, usage: Usage) -> float:
    return cost_usd(cfg, usage)
