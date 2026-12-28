"""`epigram docs search QUERY [--limit N]` and `epigram docs read PATH`: the docs of the installed version, offline."""

from __future__ import annotations

import argparse

from epigram import docs_bundle
from epigram.cli._common import EXIT_USAGE, CliError, emit


def _json_flag(parser: argparse.ArgumentParser, common: argparse.ArgumentParser) -> None:
    # `--json` is a global option; add it here only when the shared parent does not carry it yet.
    if not any("--json" in a.option_strings for a in common._actions):
        parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print one JSON object")


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("docs", parents=[common], help="search and read the bundled docs (offline)")
    dsub = p.add_subparsers(dest="docs_command", required=True, metavar="{search,read}")
    s = dsub.add_parser("search", parents=[common], help="search the docs of the installed epigram version")
    s.add_argument("query", help="search terms")
    s.add_argument("--limit", type=int, default=5, help="maximum results (default: 5)")
    _json_flag(s, common)
    s.set_defaults(func=run_search)
    r = dsub.add_parser("read", parents=[common], help="print one docs page")
    r.add_argument("path", help="page path from `epigram docs search`, e.g. guides/routing")
    _json_flag(r, common)
    r.set_defaults(func=run_read)


def run_search(args: argparse.Namespace) -> int:
    hits = docs_bundle.search(args.query, args.limit)

    def human() -> None:
        for h in hits:
            print(f"{h['path']}  {h['title']}")
            if h["snippet"]:
                print(f"  {h['snippet']}")
        if not hits:
            print("no matches")

    return emit(args, command="docs search", ok=True, data={"query": args.query, "results": hits}, human=human)


def run_read(args: argparse.Namespace) -> int:
    try:
        md = docs_bundle.read(args.path)
    except KeyError:
        word = args.path.split("/")[-1].removesuffix(".md")
        near = ", ".join(p for p in docs_bundle.paths() if word in p) or "none"
        raise CliError(
            f"no docs page {args.path!r}; similar: {near}; run `epigram docs search <query>`", EXIT_USAGE
        ) from None
    path = args.path.removesuffix(".md").strip("/")
    return emit(args, command="docs read", ok=True, data={"path": path, "content": md}, human=lambda: print(md, end=""))
