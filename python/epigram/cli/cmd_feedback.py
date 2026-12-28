"""`epigram feedback stats [--since 7d] [--json]`.

Counts and scores only: rows, rows per score, mean score and how many rows carry a correction. Never label or
correction text (the same rule as the MCP tool `epigram_feedback_stats`). Reads SQLite only.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta
from typing import Any

from epigram.cli._common import emit, load, parse_days, with_store


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("feedback", parents=[common], help="feedback counts and scores")
    cmds = p.add_subparsers(dest="action", required=True, metavar="{stats}")
    s = cmds.add_parser("stats", parents=[common], help="rows, rows per score, mean score (no feedback text)")
    s.add_argument("--since", help="only feedback posted or updated in this window, such as 7d, 2w or 24h")
    s.set_defaults(func=run_stats)


def stats(config: Any, since: str | None) -> dict[str, Any]:
    async def go(store: Any) -> Any:
        from epigram.storage.feedback_sqlite import SqliteFeedbackStore

        return await SqliteFeedbackStore(store).stats(since)

    st = with_store(config, go)
    return {
        "since": since,
        "rows": st.rows,
        "by_score": {str(k): v for k, v in sorted(st.by_score.items())},
        "mean_score": st.mean_score,
        "with_correction": st.with_correction,
    }


def run_stats(args: argparse.Namespace) -> int:
    config = load(args)
    since = (datetime.now(UTC) - timedelta(days=parse_days(args.since))).isoformat() if args.since else None
    data = stats(config, since)

    def human() -> None:
        head = f"Feedback since {since}" if since else "Feedback"
        print(f"{head}: {data['rows']} row(s)")
        for score, n in data["by_score"].items():
            print(f"  score {score:>2}: {n}")
        mean = "-" if data["mean_score"] is None else f"{data['mean_score']:.3f}"
        print(f"  mean score: {mean}")
        print(f"  with correction: {data['with_correction']}")

    return emit(args, command="feedback stats", ok=True, data=data, human=human)
