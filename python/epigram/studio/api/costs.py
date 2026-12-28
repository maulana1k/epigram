"""`GET /costs` and `GET /budgets`: usage from the usage store, and spend against the budgets of the keys."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from epigram.errors import HTTPError
from epigram.runtime.limits import limits_for
from epigram.studio.api._common import DAYS, Endpoint, require_store, tenant_names

if TYPE_CHECKING:
    from epigram.app import Epigram

COST_BY = ("tenant", "key", "model", "route", "day")
TODAY = 0  # `days=0`: only today, in UTC


def routes(app: Epigram) -> list[Endpoint]:
    async def api_costs(request: Request) -> Response:
        by = request.query_params.get("by", "tenant")
        try:
            days = int(request.query_params.get("days", "7"))
        except ValueError:
            days = -1
        if by not in COST_BY:
            raise HTTPError(422, "invalid_request", f"by must be one of {', '.join(COST_BY)}")
        if days not in (TODAY, *DAYS):
            raise HTTPError(422, "invalid_request", "days must be 0 (today), 7 or 30")
        since = datetime.now(UTC).date() - timedelta(days=max(days - 1, 0))  # today is one of them
        rows = await require_store(app).usage(since, by)  # type: ignore[arg-type]
        return JSONResponse({"by": by, "days": days, "since": since.isoformat(), "rows": rows})

    async def api_budgets(request: Request) -> Response:
        """Spend against the daily and monthly budget of every key that is not revoked: the budgets come from the
        key's `[limits.<profile>]` table (null: no budget), the spend from the usage store, for today and for this
        month in UTC, the same windows the budget check uses."""
        store = require_store(app)
        today = datetime.now(UTC).date()
        names = await asyncio.to_thread(tenant_names, app.config)
        rows = []
        for k in await store.list_keys():
            if k.revoked_at is not None:
                continue
            lim = limits_for(app.config, k.limits_profile)
            rows.append({
                "id": k.id, "prefix": k.prefix, "tenant": names.get(k.tenant_id, k.tenant_id), "scope": k.scope,
                "limits_profile": k.limits_profile,
                "budget_usd_per_day": lim.budget_usd_per_day, "budget_usd_per_month": lim.budget_usd_per_month,
                "spent_today_usd": await store.spend(k.id, today),
                "spent_month_usd": await store.spend(k.id, today.replace(day=1)),
            })
        return JSONResponse({"day": today.isoformat(), "month": today.strftime("%Y-%m"), "keys": rows})

    return [
        Endpoint("GET", "/costs", api_costs),
        Endpoint("GET", "/budgets", api_budgets),
    ]
