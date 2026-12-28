"""`epigram pii scan [FILE ...] [--kinds K,K]`: find personal data with epigram's scanner.

Reads each file (or stdin when no file or `-` is given) and reports what the scanner found as kinds and offsets
only: kind, start and end (code point offsets, end exclusive), line and column. The matched text is never printed,
returned or logged, so the output of this command is safe to paste into an issue or give to an agent.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, get_args

from epigram.cli._common import (
    EXIT_USAGE,
    CliError,
    emit,
    format_table,
    profile_of,
    read_stdin,
    refused_file,
    root_of,
)


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("pii", parents=[common], help="scan text for personal data (kinds and offsets only)")
    cmds = p.add_subparsers(dest="action", required=True, metavar="{scan}")
    s = cmds.add_parser("scan", parents=[common], help="scan files or stdin; prints kinds and offsets, never values")
    s.add_argument("files", nargs="*", help="files to scan (default: stdin; `-` also means stdin)")
    s.add_argument("--kinds", help="comma-separated detectors (default: all): email,phone,card,nik,npwp,iban,secret")
    s.set_defaults(func=run_scan)


def parse_kinds(raw: str | None) -> list[str] | None:
    from epigram.pii import PiiKind

    if not raw:
        return None
    known = get_args(PiiKind)
    kinds = [k.strip() for k in raw.split(",") if k.strip()]
    bad = [k for k in kinds if k not in known]
    if bad:
        raise CliError(f"unknown PII kind {', '.join(map(repr, bad))}; known: {', '.join(known)}", EXIT_USAGE)
    return kinds


def findings(text: str, kinds: list[str] | None) -> list[dict[str, Any]]:
    """Each match as {kind, start, end, line, column} (1-based line and column, in code points). No values."""
    from epigram import pii

    out: list[dict[str, Any]] = []
    line, line_start, pos = 1, 0, 0
    for span in pii.scan(text, kinds):  # type: ignore[arg-type]
        nl = text.count("\n", pos, span.start)
        if nl:
            line += nl
            line_start = text.rfind("\n", 0, span.start) + 1
        pos = span.start
        out.append({"kind": span.kind, "start": span.start, "end": span.end, "line": line,
                    "column": span.start - line_start + 1})
    return out


def counts(found: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for f in found:
        out[f["kind"]] = out.get(f["kind"], 0) + 1
    return dict(sorted(out.items()))


def run_scan(args: argparse.Namespace) -> int:
    kinds = parse_kinds(args.kinds)
    sources = args.files or ["-"]
    results: list[dict[str, Any]] = []
    for src in sources:
        if src == "-":
            text, name = read_stdin(), "<stdin>"
        else:
            path = Path(src)
            reason = refused_file(path, root_of(args).resolve(), profile_of(args))
            if reason:
                raise CliError(f"refusing to read {src}: {reason}", EXIT_USAGE)
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise CliError(f"cannot read {src}: {exc.strerror or exc}") from None
            name = src
        found = findings(text, kinds)
        results.append({"file": name, "findings": found, "counts": counts(found)})
    total = sum(len(r["findings"]) for r in results)

    def human() -> None:
        rows = [(r["file"], f["line"], f["column"], f["kind"], f["start"], f["end"])
                for r in results for f in r["findings"]]
        if rows:
            print(format_table(["file", "line", "col", "kind", "start", "end"], rows))
        print(f"{total} match(es)" + (": " + ", ".join(f"{k} {n}" for k, n in counts(
            [f for r in results for f in r["findings"]]).items()) if total else ""))

    return emit(args, command="pii scan", ok=True, data={"results": results, "total": total}, human=human)
