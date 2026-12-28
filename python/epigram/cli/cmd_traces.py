"""`epigram traces [REQUEST_ID]`: one request's trace from the event log, as a waterfall.

Traces live inline in each request record, so this reads the event log only, never the network or a
server. Without a request id it shows the most recent request's trace (nothing, and success, on an empty log). A corrupt segment met while searching is
reported as warning F903 and the search goes on after it. Span text attributes are stored per `log_prompts`
(redacted by default), so nothing here re-reads raw text.

Custom span attributes and error messages are user-originated (decision R5): human output puts them after
`[untrusted]`; `--json` lists them in `data.untrusted_fields`, with `data.untrusted_notice`.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from epigram.cli._common import CliError, emit, load, wants_json
from epigram.cli.cmd_logs import UNTRUSTED_LEGEND, UNTRUSTED_MARK, mark_fields, printable
from epigram.diagnostics import Diagnostic
from epigram.errors import CoreError

BAR_WIDTH = 32


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("traces", parents=[common], help="show a request's trace (spans as a waterfall)")
    p.add_argument("request_id", nargs="?", help="the request id (X-Request-Id); default: the most recent request")
    p.set_defaults(func=run)


def find_record(directory: Path, request_id: str | None) -> tuple[dict[str, Any] | None, list[Diagnostic]]:
    """The request record with `request_id` (the last one with a trace when None), plus F903 warnings for corrupt
    segments skipped on the way."""
    from epigram import _core
    from epigram.storage.eventlog import EV_REQUEST

    warnings: list[Diagnostic] = []
    if not directory.exists():
        return None, warnings
    found: dict[str, Any] | None = None
    reader = _core.EventLogReader.open(str(directory))
    while True:
        try:
            for type_, text, _seg, _off in reader:
                if type_ != EV_REQUEST:
                    continue
                if request_id is not None and request_id not in text:  # cheap pre-filter before parsing
                    continue
                try:
                    rec = json.loads(text)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(rec, dict) or not isinstance(rec.get("trace"), dict):
                    continue
                if request_id is None or rec.get("request_id") == request_id:
                    found = rec
                    if request_id is not None:
                        return found, warnings
            return found, warnings
        except CoreError as exc:  # mid-file corruption: report it, the reader resumes after the bad record
            if exc.code != "Corrupt":
                raise  # it would repeat at once and never end
            warnings.append(Diagnostic.of("F903", f"corrupt event segment skipped during trace lookup: {exc}"))


def summary(rec: dict[str, Any]) -> dict[str, Any]:
    """What `epigram traces --json` and the MCP tool return: identifying fields and the trace, no prompt text."""
    keys = ("request_id", "ts", "route", "method", "status", "error_code", "latency_ms", "model", "key_source")
    return {**{k: rec.get(k) for k in keys if k in rec}, "trace": rec["trace"]}


def waterfall(trace: dict[str, Any]) -> list[str]:
    """Text lines: one span per line, indented under its parent, with offset, duration, status, a bar and attrs."""
    spans = [s for s in trace.get("spans", []) if isinstance(s, dict)]
    children: dict[Any, list[dict[str, Any]]] = {}
    for s in spans:
        children.setdefault(s.get("parent"), []).append(s)
    total = max((float(s.get("start_ms", 0)) + float(s.get("dur_ms", 0)) for s in spans), default=0.0) or 1.0
    lines: list[str] = []

    def walk(parent: Any, depth: int) -> None:
        for s in children.get(parent, []):
            start, dur = float(s.get("start_ms", 0)), float(s.get("dur_ms", 0))
            a = min(BAR_WIDTH - 1, int(start / total * BAR_WIDTH))
            b = max(a + 1, min(BAR_WIDTH, round((start + dur) / total * BAR_WIDTH)))
            bar = " " * a + "#" * (b - a) + " " * (BAR_WIDTH - b)
            name = "  " * depth + printable(str(s.get("name")))
            attrs = _attrs(s)
            lines.append(f"{name:<32} {start:>9.3f}ms {dur:>9.3f}ms  {printable(str(s.get('status', ''))):<7} |{bar}| {attrs}".rstrip())
            walk(s.get("i"), depth + 1)

    walk(None, 0)
    return lines


def _attrs(span: dict[str, Any]) -> str:
    """`k=v` pairs: epigram's own first, then the user-originated ones after the untrusted mark."""
    from epigram.mcp.tools import _split_trace

    trace, _ = _split_trace({"spans": [span]})
    own = trace["spans"][0]["attrs"]
    parts = [printable(f"{k}={v}") for k, v in own.items()]
    theirs = [printable(f"{k}={v}") for k, v in (span.get("attrs") or {}).items() if k not in own]
    if theirs:  # the values as stored, not capped copies
        parts += [UNTRUSTED_MARK, *theirs]
    return " ".join(parts)


def run(args: argparse.Namespace) -> int:
    from epigram.storage import events_dir

    config = load(args)
    rec, warnings = find_record(events_dir(config), args.request_id)
    if rec is None and args.request_id is None:  # like `epigram logs tail` on an empty log: nothing to show, not a failure
        return emit(args, command="traces", ok=True, data=None, diagnostics=warnings,
                    human=lambda: print("no request with a trace in the event log yet"))
    if rec is None:
        what = f"request {args.request_id!r}"
        for w in warnings:
            print(w.render(), file=sys.stderr)
        raise CliError(f"no trace for {what} in the event log (see `epigram logs tail` for request ids)")
    data = summary(rec)
    if wants_json(args):
        mark_fields(data, [data])

    def human() -> None:
        tr = rec["trace"]
        print(printable(f"request {rec.get('request_id')}  trace {tr.get('trace_id')}  {rec.get('method', '?')} "
                        f"{rec.get('route')}  status {rec.get('status')}  {rec.get('latency_ms', 0):.1f}ms"))
        print(f"{'span':<32} {'start':>11} {'duration':>11}  status")
        lines = waterfall(tr)
        if any(UNTRUSTED_MARK in line for line in lines):
            print(UNTRUSTED_LEGEND)
        for line in lines:
            print(line)
        if tr.get("dropped"):
            print(f"({tr['dropped']} spans dropped: over [observe] max_spans)")

    return emit(args, command="traces", ok=True, data=data, diagnostics=warnings, human=human)
