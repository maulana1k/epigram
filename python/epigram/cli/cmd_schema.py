"""`epigram schema config [--out PATH]`: the JSON Schema of epigram.toml, generated from the pydantic config models."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from epigram.cli._common import CliError, emit, wants_json

JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
# Where `epigram new` writes the schema; the templates' epigram.toml points editors at it with `#:schema`.
PROJECT_SCHEMA_PATH = Path(".epigram") / "schema" / "epigram.toml.json"


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("schema", parents=[common], help="print a JSON Schema (for editors and AI agents)")
    kinds = p.add_subparsers(dest="what", required=True, metavar="{config}")
    c = kinds.add_parser("config", parents=[common], help="the JSON Schema of epigram.toml")
    c.add_argument("--out", metavar="PATH", help="write to PATH instead of stdout")
    c.set_defaults(func=run_config)


def config_schema() -> dict[str, Any]:
    """JSON Schema of the epigram.toml file (not of the loaded Config: no `root`, and `profile` holds tables)."""
    from epigram.config import EDITIONS, Config

    schema = Config.model_json_schema()
    props = schema["properties"]
    props.pop("root", None)
    schema["required"] = [r for r in schema.get("required", []) if r != "root"]
    if not schema["required"]:
        del schema["required"]
    props["edition"] = {
        "type": "string",
        "enum": list(EDITIONS),
        "title": "Edition",
        "description": "The epigram edition this project targets. Missing: warning F110. Unknown: error F111.",
    }
    # In the file, [profile.<name>] tables hold overrides merged over the top-level tables for that profile.
    props["profile"] = {
        "type": "object",
        "title": "Profiles",
        "description": "[profile.<name>] overrides, merged over the top-level tables when that profile is active.",
        "additionalProperties": {"type": "object"},
    }
    return {"$schema": JSON_SCHEMA_DIALECT, **schema, "title": "epigram.toml"}


def schema_text() -> str:
    return json.dumps(config_schema(), indent=2) + "\n"


def run_config(args: argparse.Namespace) -> int:
    text = schema_text()
    out = args.out
    if out:
        try:
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            Path(out).write_text(text, encoding="utf-8")
        except OSError as exc:
            raise CliError(f"cannot write {out}: {exc}") from exc

    def human() -> None:
        if out:
            print(f"Wrote {out}")
        else:
            print(text, end="")

    data = {"json_schema": json.loads(text), "out": out} if wants_json(args) else None
    return emit(args, command="schema config", ok=True, data=data, human=human)
