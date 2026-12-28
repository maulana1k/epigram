"""Daily and monthly spend budgets behind a protocol (seam C3).

Reservation (decision R5): before a model call the pipeline reserves the call's worst-case cost (input
estimate plus output cap at the model's prices) with `reserve`, and after it `settle`s: the reservation is released
and the real cost recorded. A call is refused (402 `budget_exceeded`) when spend plus every reservation still in
flight plus its own worst case would pass the day or month budget, so N concurrent calls cannot all pass a budget that
fits fewer. Reservations live in memory only (no SQLite write per request, decision A23) and hold within one process,
which is all A20 allows per data directory.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Protocol, runtime_checkable

from epigram.config import Config
from epigram.errors import HTTPError
from epigram.runtime.limits import limits_for
from epigram.storage.base import MetadataStore


def _utc_today() -> date:
    return datetime.now(UTC).date()


@runtime_checkable
class BudgetStore(Protocol):
    async def check(self, key_id: str, profile: str, projected_usd: float) -> None:
        """Raise HTTPError 402 `budget_exceeded` when spend + reserved + projected exceeds the day or month budget.
        Reserves nothing."""
        ...

    async def reserve(self, key_id: str, profile: str, worst_usd: float) -> float:
        """Like `check`, then hold `worst_usd` against the key until `settle`. Returns the amount held (0 when the
        profile has no budget); pass it to `settle`."""
        ...

    async def settle(self, key_id: str, held_usd: float, usd: float) -> None:
        """Release a reservation of `held_usd` and record the real cost `usd` (either may be 0)."""
        ...

    async def record(self, key_id: str, usd: float) -> None: ...


@dataclass
class _Spend:
    day: date
    today: float
    month: float
    held: float = 0.0  # worst-case cost of the calls in flight (reserved, not yet settled)


class LocalBudgets:
    """Caches each key's spend for today and this month (UTC) in memory, loaded from `MetadataStore.spend`."""

    def __init__(self, store: MetadataStore, config: Config, today: Callable[[], date] = _utc_today):
        self.store = store
        self.config = config
        self._today = today
        self._cache: dict[str, _Spend] = {}

    async def _spend(self, key_id: str) -> _Spend:
        today = self._today()
        cur = self._cache.get(key_id)
        if cur is not None and cur.day == today:
            return cur
        if cur is not None and (cur.day.year, cur.day.month) == (today.year, today.month):
            fresh = _Spend(day=today, today=0.0, month=cur.month)  # new day, same month: keep the month total
        else:
            spent_today = await self.store.spend(key_id, today)
            spent_month = await self.store.spend(key_id, today.replace(day=1))
            fresh = _Spend(day=today, today=spent_today, month=spent_month)
        current = self._cache.get(key_id)
        if current is not None and current.day == today:
            return current  # another request loaded it while we awaited
        if current is not None:
            fresh.held = current.held  # reservations in flight carry over to the new day and month
        self._cache[key_id] = fresh
        return fresh

    async def check(self, key_id: str, profile: str, projected_usd: float) -> None:
        lim = limits_for(self.config, profile)
        if lim.budget_usd_per_day is None and lim.budget_usd_per_month is None:
            return
        self._refuse_over(await self._spend(key_id), lim.budget_usd_per_day, lim.budget_usd_per_month, projected_usd)

    async def reserve(self, key_id: str, profile: str, worst_usd: float) -> float:
        lim = limits_for(self.config, profile)
        if lim.budget_usd_per_day is None and lim.budget_usd_per_month is None:
            return 0.0
        s = await self._spend(key_id)
        # No await between the test and the hold: concurrent calls on the event loop see each other's holds.
        self._refuse_over(s, lim.budget_usd_per_day, lim.budget_usd_per_month, worst_usd)
        held = max(worst_usd, 0.0)
        s.held += held
        return held

    async def settle(self, key_id: str, held_usd: float, usd: float) -> None:
        if held_usd > 0:
            cur = self._cache.get(key_id)
            if cur is not None:
                cur.held = max(cur.held - held_usd, 0.0)
        await self.record(key_id, usd)

    @staticmethod
    def _refuse_over(s: _Spend, per_day: float | None, per_month: float | None, worst_usd: float) -> None:
        for limit, spent, period in ((per_day, s.today, "daily"), (per_month, s.month, "monthly")):
            if limit is not None and spent + s.held + worst_usd > limit:
                raise HTTPError(
                    402, "budget_exceeded",
                    f"{period} budget of ${limit:.2f} reached: spent ${spent:.4f}, ${s.held:.4f} reserved by calls in "
                    f"progress, and this call reserves up to ${worst_usd:.4f} (input estimate plus output cap at the "
                    "model's prices) before it runs",
                )

    async def record(self, key_id: str, usd: float) -> None:
        if usd <= 0:
            return
        s = await self._spend(key_id)
        s.today += usd
        s.month += usd
