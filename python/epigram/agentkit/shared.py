"""Skills, helper agents and hooks for Codex and Grok Build, written from the Claude Code kit.

The Claude kit is the only source of the texts, so the three agents cannot drift apart. The files are generated when
the kit is written, not stored a second time in the package.
"""

from __future__ import annotations

import json

SKILLS_DIR = ".agents/skills/"  # read by Codex and by Grok Build
_CLAUDE_SKILLS = ".claude/skills/"
_CLAUDE_AGENTS = ".claude/agents/"


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """The `key: value` frontmatter of a kit file and the text after it."""
    lines = text.split("\n")
    end = lines.index("---", 1)
    meta = {}
    for line in lines[1:end]:
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    return meta, "\n".join(lines[end + 1 :]).lstrip("\n")


def _read_only(meta: dict[str, str]) -> bool:
    return not {"Edit", "Write"} & {t.strip() for t in meta.get("tools", "").split(",")}


def _codex_agent(text: str) -> str:
    meta, body = split_frontmatter(text)
    if "'''" in body:
        raise ValueError(f"{meta['name']}: the text cannot hold ''' (it is written as a TOML literal string)")
    # A JSON string is a valid TOML basic string.
    return (
        f"name = {json.dumps(meta['name'])}\n"
        f"description = {json.dumps(meta['description'])}\n"
        f"developer_instructions = '''\n{body.rstrip()}\n'''\n"
    )


def _grok_agent(text: str) -> str:
    meta, body = split_frontmatter(text)
    head = [f"name: {meta['name']}", f"description: {meta['description']}", "model: inherit"]
    if _read_only(meta):
        head.append("readonly: true")
    return "---\n" + "\n".join(head) + "\n---\n\n" + body


def shared_files(agent: str, claude_kit: dict[str, str]) -> dict[str, str]:
    """Project path -> text of the generated files for `agent`; empty for `claude`, which has the originals."""
    if agent not in ("codex", "grok"):
        return {}
    out = {}
    for path, text in claude_kit.items():
        if path.startswith(_CLAUDE_SKILLS):
            out[SKILLS_DIR + path.removeprefix(_CLAUDE_SKILLS)] = text
        elif path.startswith(_CLAUDE_AGENTS):
            name = path.removeprefix(_CLAUDE_AGENTS).removesuffix(".md")
            if agent == "codex":
                out[f".codex/agents/{name}.toml"] = _codex_agent(text)
            else:
                out[f".cursor/agents/{name}.md"] = _grok_agent(text)
    return out
