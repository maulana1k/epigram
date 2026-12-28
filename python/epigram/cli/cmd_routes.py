"""`epigram routes` and `epigram openapi`. Neither starts the app nor loads a model."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from epigram.cli._common import EXIT_OK, CliError, emit, format_table, load, root_of, wants_json


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("routes", parents=[common], help="list the app's routes (no server, no models)")
    p.set_defaults(func=run_routes)
    o = sub.add_parser("openapi", parents=[common], help="write the OpenAPI 3.1 document for the app's routes")
    o.add_argument("--out", metavar="PATH", help="write to PATH instead of stdout")
    o.set_defaults(func=run_openapi)


def run_routes(args: argparse.Namespace) -> int:
    from epigram.openapi import routes_table

    config = load(args)
    rows = routes_table(root_of(args), config=config)

    def human() -> None:
        if not rows:
            print("no routes (add files under app/routes/)")
            return
        print(format_table(
            ("METHOD", "PATH", "KIND", "MODEL", "FILE", "HANDLER"),
            [(r["method"], r["path"], r["kind"], r["model"] or "-", r["file"], r["handler"]) for r in rows],
        ))

    return emit(args, command="routes", ok=True, data={"routes": rows}, human=human)


def run_openapi(args: argparse.Namespace) -> int:
    from epigram.openapi import openapi_document

    config = load(args)
    doc = openapi_document(root_of(args), config=config)
    text = json.dumps(doc, indent=2) + "\n"
    out = getattr(args, "out", None)
    if out:
        try:
            Path(out).write_text(text, encoding="utf-8")
        except OSError as exc:
            raise CliError(f"cannot write {out}: {exc}") from exc

    def human() -> None:
        if out:
            print(f"wrote {out}")
        else:
            print(text, end="")

    data = {"openapi": doc, "out": out} if wants_json(args) else None
    emit(args, command="openapi", ok=True, data=data, human=human)
    return EXIT_OK
