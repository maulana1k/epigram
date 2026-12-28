"""`epigram api [SYMBOL]`: the public epigram API, from the committed manifest."""

from __future__ import annotations

import argparse

from epigram.cli._common import emit, format_table


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("api", parents=[common], help="list the public epigram API, or show one symbol")
    p.add_argument("symbol", nargs="?", help="a name such as `chat` or `Epigram.add_route`")
    p.set_defaults(func=run)


def _show(entry: dict) -> None:
    sig = entry.get("signature")
    print(f"{entry['name']}{sig or ''}")
    kind = entry.get("kind")
    print(f"  kind:      {kind}")
    print(f"  stability: {entry.get('stability')}")
    if entry.get("docs"):
        print(f"  docs:      {entry['docs']}")
    if entry.get("doc"):
        print(f"  {entry['doc']}")
    if entry.get("options"):
        print("  options:")
        for o in entry["options"]:
            default = "required" if o["required"] else f"default {o['default']}"
            print(f"    {o['name']}: {o['type']} ({default})")
    if entry.get("members"):
        print("  members:")
        for m in entry["members"]:
            print(f"    {m['name']}{m['signature'] or ''}  [{m['kind']}]")


def run(args: argparse.Namespace) -> int:
    from epigram.api_manifest import load, lookup

    manifest = load()
    if not args.symbol:
        symbols = list(manifest["symbols"].values())

        def human() -> None:
            rows = [(s["name"], s["kind"], s["stability"], s["doc"]) for s in symbols]
            print(format_table(["name", "kind", "stability", "summary"], rows))

        return emit(args, command="api", ok=True, data={"symbols": symbols}, human=human)

    result = lookup(args.symbol, manifest)
    if isinstance(result, dict):
        return emit(args, command="api", ok=True, data=result, human=lambda: _show(result))
    return emit(args, command="api", ok=False, diagnostics=[result])
