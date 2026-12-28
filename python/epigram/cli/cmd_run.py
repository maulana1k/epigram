"""`epigram run [--host] [--port] [--workers 1]`: production server (prod profile, graceful drain)."""

from __future__ import annotations

import argparse

from epigram.cli._serve import serve


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("run", parents=[common], help="run the production server (prod profile)")
    p.add_argument("--host", help="bind address (default: [server].host)")
    p.add_argument("--port", type=int, help="port (default: [server].port)")
    p.add_argument("--workers", type=int, default=1, help="worker processes (default: 1)")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    return serve(args, default_profile="prod", reload=False)
