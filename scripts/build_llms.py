#!/usr/bin/env python3
"""Build python/epigram/_docs/llms.txt (index) and llms-full.txt (all pages) from docs/content.

Each llms.txt line links to the raw page source: `<base>/<path>.md`. The base is relative
(`content`, matching docs/content next to the site) unless `--base-url URL` or EPIGRAM_DOCS_BASE_URL
is given. Deterministic. `--check` writes nothing and exits 1 when the committed outputs are stale.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CONTENT = REPO / "docs" / "content"
OUT = REPO / "python" / "epigram" / "_docs"
DEFAULT_BASE = "content"


def description(md: str) -> str:
    """First paragraph after the title that is not a callout, flattened to one line."""
    for block in re.split(r"\n\s*\n", md.split("\n", 1)[1] if "\n" in md else ""):
        block = block.strip()
        if block and not block.startswith((">", "#", "```", "|", "-", "<!--")):
            return " ".join(block.split())
    return ""


def build(base: str = DEFAULT_BASE) -> dict[str, str]:
    base = base.rstrip("/")
    nav = json.loads((CONTENT / "nav.json").read_text())
    index = ["# epigram", "", "> Documentation of the installed epigram version. One page per line: title (link to the plain Markdown source), description.", ""]
    full = []
    for section in nav:
        index += [f"## {section['title']}", ""]
        for page in section["pages"]:
            md = (CONTENT / f"{page['path']}.md").read_text()
            index.append(f"- [{page['title']}]({base}/{page['path']}.md): {description(md)}".rstrip())
            full.append(f"# {page['path']}\n\n{md.strip()}\n")
        index.append("")
    return {"llms.txt": "\n".join(index).rstrip() + "\n", "llms-full.txt": "\n".join(full)}


def stale(base: str = DEFAULT_BASE) -> list[str]:
    return [n for n, text in build(base).items() if not (OUT / n).exists() or (OUT / n).read_text() != text]


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", metavar="URL", default=os.environ.get("EPIGRAM_DOCS_BASE_URL") or DEFAULT_BASE,
                    help="base of the page links (default: EPIGRAM_DOCS_BASE_URL, else content)")
    ap.add_argument("--check", action="store_true", help="write nothing; exit 1 when the committed outputs are stale")
    args = ap.parse_args(argv)
    base = args.base_url
    if args.check:
        bad = stale(base)
        for n in bad:
            print(f"python/epigram/_docs/{n} is stale; run: python3 scripts/build_llms.py")
        return 1 if bad else 0
    OUT.mkdir(parents=True, exist_ok=True)
    for n, text in build(base).items():
        (OUT / n).write_text(text)
        print(f"wrote python/epigram/_docs/{n} ({len(text)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
