"""`epigram prompts list|show|diff`: read the prompt registry, change nothing.

- `list`: every version in `prompts/` with its variables, description, model, SHA-256 and whether it is recorded in
  `prompt_versions` (`recorded`, `not_recorded`, or `changed` when the file no longer matches the recorded hash, F211).
- `show <name>[@<version>]`: one version's front matter fields and body (without a version, the highest).
- `diff <ref> <ref>`: a unified diff of two versions' files.

Prompt files are project-authored, so their text is printed as is (it is not user-originated). The registry is read
with the same loader as startup, so a broken file is F210 here too. SQLite is opened read-only and never created.
"""

from __future__ import annotations

import argparse
import difflib
import sqlite3
from pathlib import Path
from typing import Any

from epigram.cli._common import EXIT_USAGE, CliError, emit, format_table, load, root_of
from epigram.diagnostics import visible


def add_parser(sub: argparse._SubParsersAction, common: argparse.ArgumentParser) -> None:
    p = sub.add_parser("prompts", parents=[common], help="list, show and compare prompt versions")
    cmds = p.add_subparsers(dest="action", required=True, metavar="{list,show,diff}")
    ls = cmds.add_parser("list", parents=[common], help="every prompt version, and whether it is recorded")
    ls.set_defaults(func=run_list)
    sh = cmds.add_parser("show", parents=[common], help="one prompt version's fields and body")
    sh.add_argument("ref", help="name@version, for example support@v3; a bare name shows the highest version")
    sh.set_defaults(func=run_show)
    df = cmds.add_parser("diff", parents=[common], help="unified diff of two prompt versions' files")
    df.add_argument("old", help="name@version, for example support@v3")
    df.add_argument("new", help="name@version, for example support@v4")
    df.set_defaults(func=run_diff)


# ------------------------------------------------------------------ shared with the MCP tool and Studio


def registry(root: Path) -> Any:
    """The project's prompts, loaded as at startup. A broken file raises StartupError (F210)."""
    from epigram.conventions.prompts import discover_prompts

    return discover_prompts(root)


def recorded(config: Any) -> dict[tuple[str, str], tuple[str, str]]:
    """`(name, version) -> (sha256, recorded_at)` from `prompt_versions`; empty when there is no database yet."""
    from epigram.storage import db_path

    path = db_path(config)
    if not path.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return {}
    try:
        rows = conn.execute("SELECT name, version, sha256, recorded_at FROM prompt_versions").fetchall()
    except sqlite3.Error:  # migration 0006 not applied yet
        return {}
    finally:
        conn.close()
    return {(str(n), str(v)): (str(s), str(t)) for n, v, s, t in rows}


def entry(p: Any, rec: dict[tuple[str, str], tuple[str, str]], text: bool = False) -> dict[str, Any]:
    """One prompt version as JSON: `status` compares the file with the recorded hash."""
    seen = rec.get((p.name, p.version))
    status = "not_recorded" if seen is None else "recorded" if seen[0] == p.sha256 else "changed"
    out: dict[str, Any] = {
        "ref": p.ref, "name": p.name, "version": p.version, "description": p.description, "model": p.model,
        "variables": list(p.variables), "sha256": p.sha256, "file": f"prompts/{p.name}.{p.version}.md",
        "status": status, "recorded_at": seen[1] if seen else None,
    }
    if text:
        out["text"] = p.text
    return out


def list_prompts(root: Path, config: Any) -> list[dict[str, Any]]:
    rec = recorded(config)
    return [entry(p, rec) for p in registry(root)]


def find(reg: Any, ref: str) -> Any:
    """`name@version`, or a bare name for the highest version. Raises CliError (exit 2) when unknown."""
    from epigram.conventions.prompts import PromptNotFound

    try:
        return reg.resolve(ref) if "@" in ref else reg.get(ref)
    except PromptNotFound as exc:
        raise CliError(str(exc), EXIT_USAGE) from None


def show(root: Path, config: Any, ref: str) -> dict[str, Any]:
    return entry(find(registry(root), ref), recorded(config), text=True)


def diff(root: Path, old_ref: str, new_ref: str) -> dict[str, Any]:
    """A unified diff of the two versions' whole files (front matter included)."""
    reg = registry(root)
    old, new = find(reg, old_ref), find(reg, new_ref)
    a_file, b_file = f"prompts/{old.name}.{old.version}.md", f"prompts/{new.name}.{new.version}.md"
    a = (root / a_file).read_text(encoding="utf-8").splitlines(keepends=True)
    b = (root / b_file).read_text(encoding="utf-8").splitlines(keepends=True)
    lines = [ln if ln.endswith("\n") else ln + "\n" for ln in difflib.unified_diff(a, b, a_file, b_file)]
    return {
        "old": old.ref, "new": new.ref, "same": not lines, "diff": "".join(lines),
        "variables_added": [v for v in new.variables if v not in old.variables],
        "variables_removed": [v for v in old.variables if v not in new.variables],
    }


# ------------------------------------------------------------------ commands


def run_list(args: argparse.Namespace) -> int:
    config = load(args)
    rows = list_prompts(root_of(args), config)

    def human() -> None:
        if not rows:
            print("no prompts (add prompts/<name>.<version>.md, for example prompts/support.v1.md)")
            return
        print(format_table(
            ["PROMPT", "VARIABLES", "STATUS", "SHA256", "DESCRIPTION"],
            [(r["ref"], ", ".join(r["variables"]) or "-", r["status"], r["sha256"][:12], r["description"] or "")
             for r in rows],
        ))

    return emit(args, command="prompts list", ok=True, data={"prompts": rows}, human=human)


def run_show(args: argparse.Namespace) -> int:
    config = load(args)
    data = show(root_of(args), config, args.ref)

    def human() -> None:
        print(f"{data['ref']}  ({data['file']}, {data['status']})")
        for key in ("description", "model"):
            if data[key]:
                print(f"{key}: {visible(data[key])}")
        print(f"variables: {', '.join(data['variables']) or 'none'}")
        print(f"sha256: {data['sha256']}")
        print()
        print(visible(data["text"], keep="\n\t"), end="" if data["text"].endswith("\n") else "\n")

    return emit(args, command="prompts show", ok=True, data=data, human=human)


def run_diff(args: argparse.Namespace) -> int:
    load(args)
    data = diff(root_of(args), args.old, args.new)

    def human() -> None:
        if data["same"]:
            print(f"{data['old']} and {data['new']} have the same text")
            return
        print(visible(data["diff"], keep="\n\t"), end="")

    return emit(args, command="prompts diff", ok=True, data=data, human=human)
