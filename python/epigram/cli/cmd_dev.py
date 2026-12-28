"""`epigram dev [--host] [--port]`: dev profile with hot reload."""

from __future__ import annotations

import argparse

from epigram.cli._serve import serve


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("dev", parents=[common], help="run with hot reload (dev profile)")
    p.add_argument("--host", help="bind address (default: [server].host)")
    p.add_argument("--port", type=int, help="port (default: [server].port)")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    return serve(args, default_profile="dev", reload=True)
