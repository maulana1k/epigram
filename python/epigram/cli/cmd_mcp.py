"""`epigram mcp`: the stdio MCP server. stdout is protocol only; logs go to stderr."""

from __future__ import annotations

import argparse

from epigram.cli._common import root_of


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("mcp", parents=[common], help="run the MCP server on stdin/stdout (for AI agents)")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    from epigram.cli._common import profile_of
    from epigram.mcp import serve_stdio

    serve_stdio(root_of(args), profile_of(args))
    return 0
