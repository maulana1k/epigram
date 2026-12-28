"""Agent adapters for the benchmark: `claude` (Claude Code headless, costs usage) and `fake` (scripted, free)."""

from __future__ import annotations

from typing import Any

AGENTS = ("claude", "fake")


def get_agent(name: str, **options: Any):
    """An adapter by name. `fake` takes `variant` (good|bad); `claude` takes `model` and `max_budget_usd`."""
    if name == "fake":
        from agents.fake import FakeAgent

        return FakeAgent(variant=options.get("variant", "good"))
    if name == "claude":
        from agents.claude import ClaudeAgent

        return ClaudeAgent(model=options.get("model"), max_budget_usd=options.get("max_budget_usd"))
    raise ValueError(f"unknown agent {name!r}; choose one of {', '.join(AGENTS)}")
