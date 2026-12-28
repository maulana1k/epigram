"""The docs of the installed epigram version, read offline from `_docs/llms-full.txt` inside the package."""

from __future__ import annotations

import re
from functools import cache
from typing import TypedDict


class Hit(TypedDict):
    path: str
    title: str
    score: int
    snippet: str


_SEP = re.compile(r"^# ([a-z0-9-]+(?:/[a-z0-9-]+)+)\n\n(?=# )", re.MULTILINE)


@cache
def _pages() -> dict[str, str]:
    """path -> page markdown, in nav order. Each page in the bundle starts with `# <path>`, a blank line, `# <Title>`."""
    from importlib import resources

    text = resources.files("epigram").joinpath("_docs", "llms-full.txt").read_text(encoding="utf-8")
    marks = list(_SEP.finditer(text))
    pages: dict[str, str] = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        pages[m[1]] = text[m.end() : end].strip() + "\n"
    return pages


def _title(md: str) -> str:
    first = md.lstrip().split("\n", 1)[0]
    return first[2:].strip() if first.startswith("# ") else ""


def paths() -> list[str]:
    return list(_pages())


def read(path: str) -> str:
    """Markdown of one page. `path` may include a trailing `.md`. KeyError if the page does not exist."""
    key = path.removesuffix(".md").strip("/")
    pages = _pages()
    if key not in pages:
        raise KeyError(path)
    return pages[key]


def _snippet(md: str, terms: list[str]) -> str:
    for line in md.splitlines()[1:]:
        if line.strip() and not line.startswith("#") and any(t in line.lower() for t in terms):
            line = " ".join(line.split())
            return line if len(line) <= 160 else line[:157] + "..."
    return ""


def search(query: str, limit: int = 5) -> list[Hit]:
    """Rank pages by simple term counts. A term in the title or path counts far more than one in the body."""
    terms = [t for t in re.findall(r"[a-z0-9_.-]+", query.lower()) if t]
    if not terms:
        return []
    hits: list[Hit] = []
    for path, md in _pages().items():
        title = _title(md)
        head = f"{title} {path}".lower()
        body = md.lower()
        score = sum(10 * head.count(t) + min(body.count(t), 10) for t in terms)
        if score:
            hits.append({"path": path, "title": title, "score": score, "snippet": _snippet(md, terms)})
    hits.sort(key=lambda h: (-h["score"], h["path"]))
    return hits[: max(limit, 0)]
