"""Managed blocks inside Markdown files.

A managed block is owned by epigram and may be rewritten by `epigram agent update`; text outside blocks belongs to the
team and is never touched.

    <!-- epigram:managed:start id=<id> v=<version> -->
    body
    <!-- epigram:managed:end id=<id> -->
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_START = re.compile(r"^<!-- epigram:managed:start id=(?P<id>[A-Za-z0-9_-]+) v=(?P<v>\S+) -->[ \t]*$", re.MULTILINE)
_END = re.compile(r"^<!-- epigram:managed:end id=(?P<id>[A-Za-z0-9_-]+) -->[ \t]*$", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class Block:
    id: str
    version: str
    body: str  # text between the marker lines, without the surrounding newlines
    start: int  # offset of the start marker in the source text
    end: int  # offset just after the end marker


def render_block(id: str, body: str, version: str) -> str:
    body = body.strip("\n")
    inner = f"{body}\n" if body else ""
    return f"<!-- epigram:managed:start id={id} v={version} -->\n{inner}<!-- epigram:managed:end id={id} -->"


def parse_blocks(text: str) -> dict[str, Block]:
    """Return every managed block by id. Raises ValueError on unclosed, mismatched, nested or duplicate blocks."""
    blocks: dict[str, Block] = {}
    pos = 0
    while True:
        start = _START.search(text, pos)
        stray = _END.search(text, pos)
        if stray and (not start or stray.start() < start.start()):
            raise ValueError(f"end marker for {stray['id']!r} without a start marker")
        if not start:
            return blocks
        end = _END.search(text, start.end())
        if not end or end["id"] != start["id"]:
            raise ValueError(f"managed block {start['id']!r} is not closed")
        if _START.search(text, start.end(), end.start()):
            raise ValueError(f"managed block {start['id']!r} contains another block")
        if start["id"] in blocks:
            raise ValueError(f"duplicate managed block {start['id']!r}")
        body = text[start.end() : end.start()].strip("\n")
        blocks[start["id"]] = Block(start["id"], start["v"], body, start.start(), end.end())
        pos = end.end()


def replace_block(text: str, id: str, body: str, version: str) -> str:
    """Rewrite one block in place (new body and version); everything outside it is untouched. KeyError if absent."""
    block = parse_blocks(text).get(id)
    if block is None:
        raise KeyError(id)
    return text[: block.start] + render_block(id, body, version) + text[block.end :]
