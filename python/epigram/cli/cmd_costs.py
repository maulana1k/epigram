"""`epigram costs [--by key|tenant|model|route|key_source] [--since 7d]`.

`UNITS` sums `usage_daily.units`: the billed units of `@predict` models priced per unit (images, pages, calls); it is 0
for language models.

`CALLS` counts each answer of a model and each one from the cache, so one request of an agent can count several times.
In the JSON data the field is `requests`.

Cache columns: `CACHE HITS` (calls answered by `@cache`), `HIT RATE` (hits over all calls in the row) and `SAVED USD` (the original cost of the replayed answers; a hit itself costs nothing).
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta

from epigram.cli._common import emit, format_table, load, parse_days, with_store

BY = ("key", "tenant", "model", "route", "key_source")  # key_source: app key ("env") vs tenant keys (BYOK)


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("costs", parents=[common], help="usage and cost table")
    p.add_argument("--by", choices=BY, default="model", help="grouping (default: model)")
    p.add_argument("--since", default="7d", help="window such as 7d, 2w, 24h (default: 7d)")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    config = load(args)
    since = datetime.now(UTC).date() - timedelta(days=max(parse_days(args.since) - 1, 0))  # today is one of them

    async def go(store):
        return await store.usage(since, args.by)

    rows = with_store(config, go)
    for r in rows:
        r["units"] = float(r.get("units") or 0.0)
        r["cache_hits"] = int(r.get("cache_hits") or 0)
        r["saved_usd"] = float(r.get("saved_usd") or 0.0)
        r["hit_rate"] = round(r["cache_hits"] / r["requests"], 4) if r["requests"] else 0.0
    headers = [args.by.upper().replace("_", " "), "CALLS", "TOKENS IN", "TOKENS OUT", "UNITS", "COST USD",
               "CACHE HITS",
               "HIT RATE", "SAVED USD"]
    table = [
        (r[args.by] + (f" ({r['prefix']})" if args.by == "key" and r.get("prefix") else ""),
         r["requests"], r["tokens_in"], r["tokens_out"], f"{r['units']:g}", f"{r['cost_usd']:.6f}", r["cache_hits"],
         f"{r['hit_rate']:.1%}", f"{r['saved_usd']:.6f}")
        for r in rows
    ]
    if table:
        requests = sum(r["requests"] for r in rows)
        hits = sum(r["cache_hits"] for r in rows)
        total = (
            "TOTAL",
            requests,
            sum(r["tokens_in"] for r in rows),
            sum(r["tokens_out"] for r in rows),
            f"{sum(r['units'] for r in rows):g}",
            f"{sum(r['cost_usd'] for r in rows):.6f}",
            hits,
            f"{(hits / requests if requests else 0.0):.1%}",
            f"{sum(r['saved_usd'] for r in rows):.6f}",
        )
        table.append(total)

    def human() -> None:
        print(f"Usage since {since.isoformat()} by {args.by}")
        print(format_table(headers, table))

    data = {"since": since.isoformat(), "by": args.by, "rows": rows}
    return emit(args, command="costs", ok=True, data=data, human=human)
