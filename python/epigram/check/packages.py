"""F520: app code imports a package that the image will not have.

`epigram dev` runs with every package installed on this machine; the image has epigram, what epigram needs, and requirements.txt.
Import names differ from package names (`yaml` is PyYAML), so the names come from the metadata of the installed packages.
Whenever that leaves a doubt, nothing is reported: a package that is not installed here, a listed package whose
dependencies are unknown, a line without a package name, an import that the code treats as optional.
"""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Iterable, Iterator
from importlib import metadata

from epigram.check.index import ProjectIndex, SourceFile, matches_module
from epigram.conventions.requirements import EPIGRAM, normalise, read
from epigram.diagnostics import Diagnostic

# Known without looking: the project, epigram and its direct dependencies, and what the Python image brings.
_PRESENT = {"epigram", "app", "epigram_app", "starlette", "uvicorn", "pydantic", "httpx", "pip", "setuptools", "wheel", "pkg_resources"}
_REQUIRES = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?")
_EXTRA = re.compile(r"""extra\s*==\s*["']([^"']+)["']""")


def _distributions() -> Iterable[metadata.Distribution]:
    return metadata.distributions()


def _optional(node: ast.AST) -> bool:
    """A `try`, an `if` (TYPE_CHECKING, a platform) or `contextlib.suppress`: the import may be meant to fail."""
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return any(isinstance(i.context_expr, ast.Call) and "suppress" in ast.unparse(i.context_expr.func) for i in node.items)
    return isinstance(node, (ast.Try, ast.TryStar, ast.If))


def _imports(tree: ast.AST) -> Iterator[tuple[str, int]]:
    """(dotted name, line) of the absolute imports that the code needs; `from a import b` is `a.b`."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.Import):
            yield from ((a.name, node.lineno) for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                yield from ((f"{node.module}.{a.name}", node.lineno) for a in node.names)
        elif not _optional(node):
            yield from _imports(node)


def _candidates(index: ProjectIndex, listed: Iterable[str]) -> dict[str, list[tuple[SourceFile, int]]]:
    """Dotted name: where it is imported, for the imports that a glance at the project does not explain."""
    from epigram.check.rules import PROVIDER_SDKS  # F501 asks to remove those, not to list them

    known = {*_PRESENT, *sys.stdlib_module_names, *(n.replace("-", "_") for n in listed)}
    out: dict[str, list[tuple[SourceFile, int]]] = {}
    for f, tree in index.parsed(index.under("app")):
        for name, line in _imports(tree):
            top = name.partition(".")[0]
            if top in known or top.lower().replace("-", "_") in known or any(matches_module(name, m) for m in PROVIDER_SDKS):
                continue
            if any((index.root / p).exists() for p in (top, f"{top}.py", f"app/{top}", f"app/{top}.py")):
                known.add(top)
                continue
            out.setdefault(name, []).append((f, line))
    return out


def _image(dists: dict[str, metadata.Distribution], wanted: dict[str, frozenset[str]]) -> set[str] | None:
    """The packages that `wanted` (name: extras) brings with it, or None when the metadata here cannot tell."""
    done: dict[str, frozenset[str]] = {}
    todo = list(wanted.items())
    while todo:
        name, extras = todo.pop()
        if name in done and extras <= done[name]:
            continue
        done[name] = extras = extras | done.get(name, frozenset())
        dist = dists.get(name)
        if dist is None:
            return None
        for line in dist.requires or ():
            spec, _, marker = line.partition(";")
            asked = {normalise(e) for e in _EXTRA.findall(marker)}
            match = _REQUIRES.match(spec)
            if match is None or (asked and not asked & extras):
                continue
            child = normalise(match[1])
            if child not in dists and marker.strip():
                continue  # for another platform or Python version
            todo.append((child, frozenset(normalise(e.strip()) for e in (match[2] or "").split(",") if e.strip())))
    return set(done)


def _provides(dist: metadata.Distribution, name: str) -> bool:
    """Whether the package installs the module. Several packages can share a folder such as `google/`, which then has no
    `__init__.py`: the second part of the name decides."""
    record = dist.read_text("RECORD") or ""  # the text: `dist.files` builds an object for every file

    def has(path: str) -> bool:
        return re.search(rf"^{re.escape(path)}(?:/__init__)?(?:\.py|\.[^/,]*(?:so|pyd)),", record, re.MULTILINE) is not None

    top, _, rest = name.partition(".")
    second = rest.partition(".")[0]
    return has(top) or bool(second) and (has(f"{top}/{second}") or f"\n{top}/{second}/" in f"\n{record}")


def missing_package(index: ProjectIndex) -> Iterable[Diagnostic]:
    if index.config is None:
        return
    listed = read(index.root)
    if listed is not None and (listed.unnamed or listed.problems):
        return
    wanted = dict(listed.packages) if listed is not None else {}
    found = _candidates(index, wanted)
    if not found:
        return
    from epigram.cli.cmd_build import extras

    dists: dict[str, metadata.Distribution] = {}
    for d in _distributions():
        if d.metadata is not None and d.metadata["Name"]:
            dists.setdefault(normalise(d.metadata["Name"]), d)
    # The image uses the prod profile and this check perhaps another one, so an extra that any profile may need counts.
    own = {e for e in extras(index.config).strip("[]").split(",") if e}
    own |= {e for e, word in (("byok", "key_source"), ("onnx", "onnx")) if word in index.toml_text}
    wanted[EPIGRAM] = wanted.get(EPIGRAM, frozenset()) | own
    image = _image(dists, wanted)
    if image is None:
        return
    out: dict[tuple[str, str], Diagnostic] = {}  # one per file and package
    for module, places in found.items():
        owners = {name for name, d in dists.items() if _provides(d, module)}
        if not owners or owners & image:
            continue
        names = " or ".join(sorted(dists[o].metadata["Name"] for o in owners))
        for f, line in places:
            top = module.partition(".")[0]
            out.setdefault((f.rel, names), Diagnostic.of(
                "F520", f"{f.rel} imports {top!r}, which will be missing in the image of `epigram build` and `epigram deploy`",
                file=f.rel, line=line, hint=f"add {names} to requirements.txt in the project root",
            ))
    yield from sorted(out.values(), key=lambda d: (d.file or "", d.line or 0))
