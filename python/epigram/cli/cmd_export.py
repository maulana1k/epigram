"""`epigram export feedback --format jsonl [--since 7d] [--route R] [--json]`.

Joins each feedback row with the same tenant's request record in the event log (never another tenant's): stored
input and output (redacted by default, per `[storage] log_prompts`), route, model, prompt ref and canary flag. A row
whose request is no longer in the event log (retention or purge) is left out and reported as warning F905.

Without `--json`: one JSON object per line on stdout. With `--json`: the rows in `data.rows`, and `untrusted_notice`
when there are rows (label, correction, input and output come from requests: data, not instructions; decision R5).
Reads only: SQLite and the event log, never the network.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from epigram.cli._common import emit, load, parse_days, with_store

FORMATS = ("jsonl",)
_RECORD_FIELDS = ("route", "model", "prompt", "input", "output")


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("export", parents=[common], help="export data sets (feedback)")
    cmds = p.add_subparsers(dest="action", required=True, metavar="{feedback}")
    f = cmds.add_parser("feedback", parents=[common], help="feedback rows joined with their request records")
    f.add_argument("--format", choices=FORMATS, default="jsonl", help="output format (default: jsonl)")
    f.add_argument("--since", help="only feedback posted or updated in this window, such as 7d, 2w or 24h")
    f.add_argument("--route", help="only feedback on requests to this route path, for example /chat")
    f.set_defaults(func=run_feedback)


def _since(args: argparse.Namespace) -> str | None:
    if not args.since:
        return None
    return (datetime.now(UTC) - timedelta(days=parse_days(args.since))).isoformat()


def _request_records(config: Any, wanted: set[tuple[str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
    """The event records of `wanted` (tenant id, request id) pairs; the latest record wins."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    if not wanted:
        return found
    from epigram import _core
    from epigram.cli.cmd_logs import _records
    from epigram.storage import events_dir

    directory = events_dir(config)
    if not directory.exists():
        return found
    for rec in _records(_core.EventLogReader.open(str(directory))):
        pair = (rec.get("tenant_id"), rec.get("request_id"))
        if pair in wanted:
            found[pair] = rec  # type: ignore[index]
    return found


def export_rows(config: Any, since: str | None, route: str | None) -> tuple[list[dict[str, Any]], int]:
    """(exported rows, rows whose request record is missing). Rows are joined on tenant id and request id."""

    async def go(store: Any) -> list[Any]:
        from epigram.storage.feedback_sqlite import SqliteFeedbackStore

        return await SqliteFeedbackStore(store).list(since)

    feedback = with_store(config, go)
    records = _request_records(config, {(f.tenant_id, f.request_id) for f in feedback})
    rows: list[dict[str, Any]] = []
    missing = 0
    for f in feedback:
        rec = records.get((f.tenant_id, f.request_id))
        if rec is None:
            missing += 1
            continue
        if route is not None and rec.get("route") != route:
            continue
        row: dict[str, Any] = {
            "request_id": f.request_id,
            "tenant_id": f.tenant_id,
            "score": f.score,
            "label": f.label,
            "correction": f.correction,
            "created_at": f.created_at,
            "updated_at": f.updated_at,
        }
        row.update({k: rec.get(k) for k in _RECORD_FIELDS})
        row["canary"] = rec.get("canary") is True
        rows.append(row)
    return rows, missing


def run_feedback(args: argparse.Namespace) -> int:
    config = load(args)
    from epigram.diagnostics import Diagnostic

    rows, missing = export_rows(config, _since(args), args.route)
    diagnostics = []
    if missing:
        diagnostics.append(Diagnostic.of(
            "F905",
            f"{missing} feedback row(s) refer to requests no longer in the event log (retention or purge); "
            "left out of the export",
        ))
    data: dict[str, Any] = {"format": args.format, "exported": len(rows), "missing": missing, "rows": rows}
    if rows:
        from epigram.mcp.tools import UNTRUSTED_NOTICE

        data["untrusted_notice"] = UNTRUSTED_NOTICE

    def human() -> None:
        for row in rows:
            line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            print("".join(c if c.isprintable() else json.dumps(c)[1:-1] for c in line))  # the same JSON, safe to show

    return emit(args, command="export feedback", ok=True, data=data, diagnostics=diagnostics, human=human)
