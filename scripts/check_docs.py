#!/usr/bin/env python3
"""Lint docs/content against docs/WRITING.md. Exit 1 on any problem.

Checks: every nav.json page exists and its first line is "# <title>"; every relative .md link
and #anchor resolves; code fences use an allowed language; no em-dashes; no raw HTML tags;
chart lines are valid and sit on a table of numbers; no pages missing from nav.json; llms.txt links each page's raw .md; the site shows View/Copy as Markdown; agent
guidance names only real commands, options, diagnostic codes and public symbols (check_names.py).
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "docs" / "content"
LANGS = {"python", "toml", "bash", "c", "text", "json"}
LINK = re.compile(r"\[(?:`[^`]+`|[^\]`])+\]\(([^)\s]+)\)")  # link text may be code that holds brackets
CHART = re.compile(r'^<!-- chart:((?: (?:title|unit|better|max|columns)=(?:"[^"]*"|[^\s"]+))+) -->$')
HTML_TAG = re.compile(r"<(/?)(div|span|br|img|a|p|script|iframe|details|summary)\b", re.IGNORECASE)


def slug(text: str) -> str:
    text = re.sub(r"[^a-z0-9\s-]", "", text.lower().replace("`", "")).strip()
    return re.sub(r"\s+", "-", text)


def anchors(md: str) -> set:
    seen, out = {}, set()
    in_code = False
    for line in md.splitlines():
        if line.startswith("```"):
            in_code = not in_code
            continue
        m = None if in_code else re.match(r"^#{1,3}\s+(.*)$", line)
        if m:
            s = slug(m.group(1).strip()) or "section"
            if s in seen:
                seen[s] += 1
                s = f"{s}-{seen[s] - 1}"
            else:
                seen[s] = 1
            out.add(s)
    return out


def chart_problems(lines: list, n: int) -> list:
    """Problems of the `<!-- chart: ... -->` line at index n: bad options, no table below, or a cell without a number."""
    m = CHART.match(lines[n])
    if not m:
        return ["comment is not a valid chart line, see docs/WRITING.md"]
    opts = {k: v.strip('"') for k, v in re.findall(r'(\w+)=("[^"]*"|\S+)', m.group(1))}
    if opts.get("better", "higher") not in ("higher", "lower"):
        return ["chart option better must be higher or lower"]
    table = []
    for line in lines[n + 1:]:
        if not line.startswith("|"):
            break
        table.append([c.strip() for c in line.strip().strip("|").split("|")])
    if len(table) < 3:
        return ["chart line needs a table directly below it"]
    cols = [int(c) - 1 for c in opts["columns"].split(",")] if "columns" in opts else range(1, len(table[0]))
    return [f"chart cell without a number: {row[0]!r}, column {k + 1}" for row in table[2:] for k in cols
            if k >= len(row) or not re.search(r"\d", row[k])]


def main() -> int:
    nav = json.loads((ROOT / "nav.json").read_text())
    pages = {p["path"]: p["title"] for sec in nav for p in sec["pages"]}
    errors = []
    texts = {}
    for path, title in pages.items():
        f = ROOT / f"{path}.md"
        if not f.exists():
            errors.append(f"{path}: missing file")
            continue
        texts[path] = f.read_text()
        first = texts[path].splitlines()[0] if texts[path] else ""
        if first != f"# {title}":
            errors.append(f"{path}: first line {first!r} should be '# {title}'")

    for f in ROOT.rglob("*.md"):
        rel = f.relative_to(ROOT).with_suffix("").as_posix()
        if rel not in pages:
            errors.append(f"{rel}: not listed in nav.json")

    for path, md in texts.items():
        in_code = False
        lines = md.splitlines()
        for n, line in enumerate(md.splitlines(), 1):
            if line.startswith("```"):
                lang = line[3:].strip()
                if not in_code and lang not in LANGS:
                    errors.append(f"{path}:{n}: code fence language {lang!r} not in {sorted(LANGS)}")
                in_code = not in_code
                continue
            if "\u2014" in line:
                errors.append(f"{path}:{n}: em-dash")
            if in_code:
                continue
            if line.startswith("<!--"):
                errors.extend(f"{path}:{n}: {p}" for p in chart_problems(lines, n - 1))
            if HTML_TAG.search(line.replace("`", "\0")) and "`" not in line:
                errors.append(f"{path}:{n}: raw HTML")
            for target in LINK.findall(line):
                if re.match(r"^https?://", target):
                    continue
                base, _, anchor = target.partition("#")
                if not base:
                    dest = path
                elif base.endswith(".md"):
                    parts = path.split("/")[:-1]
                    for p in base[:-3].split("/"):
                        if p == "..":
                            parts = parts[:-1]
                        elif p not in (".", ""):
                            parts.append(p)
                    dest = "/".join(parts)
                else:
                    errors.append(f"{path}:{n}: unsupported link {target!r}")
                    continue
                if dest not in texts:
                    errors.append(f"{path}:{n}: broken link {target!r}")
                elif anchor and anchor not in anchors(texts[dest]):
                    errors.append(f"{path}:{n}: missing anchor {target!r}")

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import build_llms
    import check_names

    errors.extend(check_names.problems())
    for name in build_llms.stale():
        errors.append(f"python/epigram/_docs/{name} is stale; run: python3 scripts/build_llms.py")

    # llms.txt must link every nav page to its raw .md, and each target must exist on disk.
    llms = (Path(__file__).resolve().parent.parent / "python" / "epigram" / "_docs" / "llms.txt").read_text()
    linked = re.findall(r"^- \[[^\]]+\]\(([^)\s]+\.md)\)", llms, re.MULTILINE)
    for path in pages:
        hits = [u for u in linked if u.endswith(f"/{path}.md") or u == f"{path}.md"]
        if len(hits) != 1:
            errors.append(f"llms.txt: expected one .md link for {path}, found {len(hits)}")
        elif not (ROOT / f"{path}.md").exists():
            errors.append(f"llms.txt: {hits[0]} does not resolve under docs/content")

    # The SPA must expose the raw Markdown of each page (see docs/assets/app.js).
    app = (ROOT.parent / "assets" / "app.js").read_text()
    for needle in ("md-link", "View as Markdown", "Copy as Markdown", '"content/" + '):
        if needle not in app:
            errors.append(f"docs/assets/app.js: missing {needle!r} (raw Markdown links)")

    for e in errors:
        print(e)
    print(f"{len(texts)} pages checked, {len(errors)} problem(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
