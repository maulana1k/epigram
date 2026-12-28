"""Budgets reserve the worst case before a call and settle to the real cost after it."""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path

import pytest
from epigram.config import Config, LimitsConfig
from epigram.errors import HTTPError
from epigram.runtime.budgets import LocalBudgets


class _Store:
    """Only `spend` is used by LocalBudgets; nothing spent yet."""

    async def spend(self, key_id: str, since: date) -> float:
        await asyncio.sleep(0)
        return 0.0


def budgets(per_day: float) -> LocalBudgets:
    config = Config(limits={"default": LimitsConfig(budget_usd_per_day=per_day, budget_usd_per_month=None)}, root=Path("."))
    return LocalBudgets(_Store(), config, today=lambda: date(2026, 12, 22))  # type: ignore[arg-type]


def test_concurrent_reservations_cannot_pass_a_budget_that_fits_fewer():
    b = budgets(1.0)

    async def call() -> bool:
        try:
            held = await b.reserve("k", "default", 0.2)  # worst case $0.20: five fit in $1.00
        except HTTPError as exc:
            assert exc.status == 402 and exc.code == "budget_exceeded"
            return False
        await asyncio.sleep(0.01)  # the model call
        await b.settle("k", held, 0.19)
        return True

    async def main() -> list[bool]:
        return await asyncio.gather(*(call() for _ in range(20)))

    ok = asyncio.run(main())
    assert sum(ok) == 5


def test_settle_releases_the_hold_and_records_the_real_cost():
    b = budgets(1.0)

    async def main() -> None:
        held = await b.reserve("k", "default", 0.9)
        with pytest.raises(HTTPError) as exc:
            await b.reserve("k", "default", 0.2)
        msg = exc.value.message
        assert "daily budget of $1.00" in msg and "$0.9000 reserved" in msg and "up to $0.2000" in msg
        await b.settle("k", held, 0.1)  # real cost far below the worst case
        await b.reserve("k", "default", 0.85)  # 0.1 spent + 0.85 fits
        with pytest.raises(HTTPError):
            await b.check("k", "default", 0.1)  # check counts holds too
        cur = b._cache["k"]
        assert cur.today == pytest.approx(0.1) and cur.held == pytest.approx(0.85)

    asyncio.run(main())


def test_release_without_cost_and_no_budget_profile():
    b = budgets(1.0)

    async def main() -> None:
        held = await b.reserve("k", "default", 1.0)
        await b.settle("k", held, 0.0)  # the call failed before anything was generated
        assert b._cache["k"].held == 0 and b._cache["k"].today == 0
        none = LimitsConfig(budget_usd_per_day=None, budget_usd_per_month=None)
        free = LocalBudgets(_Store(), Config(limits={"default": none}, root=Path(".")))  # type: ignore[arg-type]
        assert await free.reserve("k", "default", 1e9) == 0.0

    asyncio.run(main())
