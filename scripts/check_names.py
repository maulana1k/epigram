"""Names in agent guidance must exist (decision R5): `epigram` commands and options against the real CLI parser, diagnostic
codes against `epigram.diagnostics.CODES`, imports from `epigram` against `epigram.__all__` and `api_manifest.json`.
A bare `--option` code span is checked in the kits and templates only (docs pages also name other tools' options).

Read by `check_docs.py`. Scans the agent kits, the templates' AGENTS.md files and every docs page. A
`> **Planned:**` callout is skipped. One that opens a section (at most one paragraph before it) also marks the rest
of the section, and the page status callout ("not implemented yet") marks the whole page. The decision log and roadmap discuss commands that do not exist
yet, so their commands are not checked. Needs only the standard library.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "python"))

CODE = re.compile(r"\bF\d{3}\b")
FENCE = re.compile(r"^\s*(`{3,})\s*([\w-]*)")
SPAN = re.compile(r"(?<!`)`([^`]+)`(?!`)")
# `epigram` in command position inside a shell line.
INVOKE = re.compile(r"(?:^\s*(?:\$\s+)?|&&\s*|\|\|?\s+|;\s+|\$\(|\buv run\s+)(?:\S*\.venv[\w-]*/bin/)?epigram(?=\s|$)")
IMPORT = re.compile(r"^\s*(?:>>>\s*)?from\s+epigram((?:\.\w+)*)\s+import\s+(\([^)]*\)|[^\n#(]+)", re.MULTILINE)
SHELL_END = {"|", "||", "&&", ";", ">", ">>", "<", "&", "#"}
SHELL_LANGS = {"", "bash", "sh", "shell"}
PLANS = {"docs/content/contributing/decisions.md", "docs/content/contributing/roadmap.md"}


def guidance_files() -> list[Path]:
    pkg = REPO / "python" / "epigram"
    return sorted([
        *(p for p in (pkg / "agentkit" / "kits").rglob("*") if p.is_file() and "__pycache__" not in p.parts),
        *(pkg / "templates").rglob("AGENTS.md"),
        *(REPO / "docs" / "content").rglob("*.md"),
    ])


def _drop_planned(text: str) -> list[str]:
    """The lines of `text`, with the planned ones blanked (line numbers stay)."""
    out: list[str] = []
    quote = fenced = False
    level = blocks = 0  # of the current section: heading level, paragraphs seen since the heading
    planned = 0  # heading level of the planned section, 0 when none
    blank = True
    for line in text.splitlines():
        if FENCE.match(line):
            fenced = not fenced
        heading = None if fenced else re.match(r"(#{1,6})\s", line)
        if heading:
            level, blocks = len(heading.group(1)), 0
            if level <= planned:
                planned = 0
        if line.startswith(">"):
            if "**Planned:**" in line:
                quote = True
                # On a page (level 1) only the WRITING.md status callout covers everything below it.
                if blocks <= 1 and not planned and (level > 1 or "not implemented yet" in line):
                    planned = level
        else:
            quote = False
            if blank and line.strip() and not heading:
                blocks += 1
        blank = not line.strip() or bool(heading)
        out.append("" if quote or planned else line)
    return out


def _snippets(lines: list[str]) -> list[tuple[int, str, str]]:
    """(line number, kind, text): `shell` lines of fenced blocks and inline code `span`s (which may wrap a line)."""
    out: list[tuple[int, str, str]] = []
    prose: list[str] = []
    start = 0
    fence = lang = ""

    def flush() -> None:
        block = "\n".join(prose)
        for m in SPAN.finditer(block):
            out.append((start + block.count("\n", 0, m.start()), "span", " ".join(m.group(1).split())))
        prose.clear()

    joined = ""
    for n, line in enumerate(lines, 1):
        m = FENCE.match(line)
        if fence:
            if m and m.group(1).startswith(fence) and not m.group(2):
                fence = ""
            elif lang in SHELL_LANGS:
                if not joined:
                    first = n
                joined += line.rstrip().removesuffix("\\")
                if not line.rstrip().endswith("\\"):
                    out.append((first, "shell", joined))
                    joined = ""
        elif m:
            flush()
            fence, lang = m.group(1), m.group(2)
        elif not line.strip():
            flush()
        else:
            if not prose:
                start = n
            prose.append(line)
    flush()
    return out


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return {}


def _all_options(parser: argparse.ArgumentParser) -> set[str]:
    out = set(parser._option_string_actions)
    for sub in _subcommands(parser).values():
        out |= _all_options(sub)
    return out


def check_command(parser: argparse.ArgumentParser, args: str) -> str | None:
    """The first unknown command or option in `epigram <args>`, or None."""
    name, chosen = "epigram", [parser]  # several parsers after an alternation such as `jobs list|show`
    tokens = iter(args.split())
    for raw in tokens:
        if raw in SHELL_END or raw.startswith("#") or raw == "--":
            break
        token = raw.strip("[](){}.,:;'\"")
        if not token:
            continue
        if token.startswith("-"):
            for option in token.split("|"):
                flag, eq, _ = option.partition("=")
                actions = [p._option_string_actions.get(flag) for p in chosen]
                if not any(actions):
                    if name == "epigram test":
                        return None  # everything else goes to pytest
                    return f"unknown option {flag!r} of `{name}`"
                if not eq and next(a for a in actions if a).nargs != 0:
                    next(tokens, None)
            continue
        choices = {k: v for p in chosen for k, v in _subcommands(p).items()}
        if not choices:
            continue  # a positional argument
        words = token.split("|") if "|" in token else token.split("/")
        if not all(re.fullmatch(r"[a-z][a-z0-9-]*", w) for w in words):
            break  # a placeholder such as <command>
        unknown = [w for w in words if w not in choices]
        if unknown:
            return f"unknown command `{name} {unknown[0]}`"
        name, chosen = f"{name} {words[0]}", [choices[w] for w in words]
    return None


def public_names() -> set[str]:
    import epigram

    manifest = json.loads((REPO / "python" / "epigram" / "api_manifest.json").read_text())
    names = set(epigram.__all__) | {"__version__"}
    for symbol in manifest["symbols"]:
        parts = symbol.split(".")
        names.update(".".join(parts[: i + 1]) for i in range(len(parts)))
    return names


def check_imports(text: str, names: set[str]) -> list[tuple[int, str]]:
    """(line number, message) for every name imported from `epigram` that is not public. A public submodule
    (`epigram.testing`) only has to define the name."""
    out = []
    for m in IMPORT.finditer(text):
        module = m.group(1).lstrip(".")
        line = text.count("\n", 0, m.start(1)) + 1
        base = REPO / "python" / "epigram" / module.replace(".", "/")
        source = next((f for f in (base.with_suffix(".py"), base / "__init__.py") if module and f.is_file()), None)
        if module and source is None:
            out.append((line, f"unknown module `epigram.{module}`"))
            continue
        imported = re.sub(r"#[^\n]*", "", m.group(2)).strip("() \n")
        for item in imported.split(","):
            words = item.split()
            if not words or not words[0].isidentifier():
                continue
            name = words[0]
            full = f"{module}.{name}" if module else name
            if full in names:
                continue
            if source and re.search(rf"^(?:class|def|async def)\s+{name}\b|^{name}\s*[:=]|^from .*\bimport\b.*\b{name}\b",
                                    source.read_text(), re.MULTILINE):
                continue
            out.append((line, f"`epigram{'.' + module if module else ''}` has no public name `{name}`"))
    return out


def check_text(text: str, parser: argparse.ArgumentParser, names: set[str], codes: set[str],
               options: set[str] | None = None, commands: bool = True) -> list[tuple[int, str]]:
    lines = _drop_planned(text)
    body = "\n".join(lines)
    out = [(n, f"unknown diagnostic code {c}") for n, line in enumerate(lines, 1)
           for c in CODE.findall(line) if c not in codes]
    out += check_imports(body, names)
    for n, kind, snippet in _snippets(lines):
        found = list(INVOKE.finditer(snippet)) if commands else []
        for m in found:
            problem = check_command(parser, snippet[m.end():])
            if problem:
                out.append((n, problem))
        if options is not None and kind == "span" and snippet.startswith("--"):
            flag = re.split(r"[ =|]", snippet)[0]
            if len(flag) > 2 and flag not in options:
                out.append((n, f"unknown option {flag!r}"))
    return sorted(out)


def problems() -> list[str]:
    from epigram.cli.main import build_parser
    from epigram.diagnostics import CODES

    parser = build_parser()
    names, codes, options = public_names(), set(CODES), _all_options(parser)
    out = []
    for f in guidance_files():
        rel = f.relative_to(REPO).as_posix()
        found = check_text(f.read_text(encoding="utf-8"), parser, names, codes,
                           None if rel.startswith("docs/") else options, commands=rel not in PLANS)
        out += [f"{rel}:{n}: {message}" for n, message in found]
    return out
