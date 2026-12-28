"""ProjectIndex: the parsed source of a project, built once per `epigram check` run.

Holds the AST of every ``.py`` file under ``app/`` and ``tests/`` (plus any file named on the command line), the
raw ``epigram.toml`` table, the validated config when it is valid, and the scope given by ``PATHS``. Stages and
rules are pure functions over this index.
"""

from __future__ import annotations

import ast
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from epigram.config import Config

SOURCE_DIRS = ("app", "tests")
_SKIP_DIRS = {"__pycache__", "node_modules"}


@dataclass(slots=True)
class SourceFile:
    rel: str  # project-relative POSIX path
    path: Path
    text: str
    tree: ast.Module | None  # None when the file does not parse
    error: SyntaxError | None = None

    @property
    def module(self) -> str | None:
        """Dotted module name (``app.routes.chat``), or None when the path is not importable by name."""
        parts = Path(self.rel).with_suffix("").parts
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        return ".".join(parts) if parts else None


@dataclass(slots=True)
class ProjectIndex:
    root: Path
    files: dict[str, SourceFile]
    scope: frozenset[str] | None = None  # None: the whole project
    config: Config | None = None  # set by the config stage when epigram.toml is valid
    toml: dict[str, Any] | None = None  # raw epigram.toml (before profiles), None when unreadable
    toml_text: str = ""
    profile: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)  # stage-to-stage notes

    def in_scope(self, rel: str | None) -> bool:
        return self.scope is None or rel is None or rel in self.scope

    def under(self, prefix: str) -> Iterator[SourceFile]:
        """Files whose path is ``prefix`` or below it (``app``, ``app/routes``, ``tests``)."""
        prefix = prefix.rstrip("/")
        for rel, f in self.files.items():
            if rel == prefix or rel.startswith(prefix + "/"):
                yield f

    def parsed(self, files: Iterable[SourceFile]) -> Iterator[tuple[SourceFile, ast.Module]]:
        for f in files:
            if f.tree is not None:
                yield f, f.tree

    def line_of(self, needle: str) -> int | None:
        """1-based line of the first epigram.toml line that starts with ``needle`` (after whitespace)."""
        for i, line in enumerate(self.toml_text.splitlines(), 1):
            if line.lstrip().startswith(needle):
                return i
        return None


def _walk(directory: Path) -> Iterator[Path]:
    if not directory.is_dir():
        return
    for p in sorted(directory.rglob("*.py")):
        rel_parts = p.relative_to(directory).parts
        if any(part in _SKIP_DIRS or part.startswith(".") for part in rel_parts[:-1]):
            continue
        yield p


def _read(root: Path, path: Path) -> SourceFile:
    rel = path.resolve().relative_to(root).as_posix()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return SourceFile(rel, path, "", None, SyntaxError(str(exc)))
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError as exc:
        return SourceFile(rel, path, text, None, exc)
    return SourceFile(rel, path, text, tree)


def build_index(root: Path, scope: Iterable[Path] | None = None) -> ProjectIndex:
    """Parse ``app/`` and ``tests/`` (and the scoped files) under ``root`` once."""
    root = Path(root).resolve()
    paths = [p for d in SOURCE_DIRS for p in _walk(root / d)]
    scope_rel: frozenset[str] | None = None
    if scope is not None:
        scoped = [Path(p).resolve() for p in scope]
        scope_rel = frozenset(p.relative_to(root).as_posix() for p in scoped)
        paths += [p for p in scoped if p.suffix == ".py"]
    files: dict[str, SourceFile] = {}
    for p in paths:
        f = _read(root, p)
        files.setdefault(f.rel, f)
    toml_path = root / "epigram.toml"
    toml_text = ""
    toml: dict[str, Any] | None = None
    try:
        toml_text = toml_path.read_text(encoding="utf-8")
        toml = tomllib.loads(toml_text)
    except (OSError, ValueError, RecursionError):
        toml = None
    return ProjectIndex(root=root, files=files, scope=scope_rel, toml=toml, toml_text=toml_text)


# -- AST helpers shared by the api stage and the rules ------------------------------------------------------------
def walk(tree: ast.Module) -> list[ast.AST]:
    """``ast.walk`` over a whole file, done once: some twenty rules read every file, and the walk is most of the cost
    on a large project. The list is kept on the tree, which nothing changes after parsing."""
    nodes = getattr(tree, "_epigram_nodes", None)
    if nodes is None:
        nodes = tree._epigram_nodes = list(ast.walk(tree))  # type: ignore[attr-defined]
    return nodes


def import_aliases(tree: ast.Module, module: str | None = None) -> dict[str, str]:
    """Local name -> full dotted name for every import in the module (any nesting level).

    ``import a.b`` binds ``a`` -> ``a``; ``import a.b as c`` binds ``c`` -> ``a.b``; ``from a import b as c`` binds
    ``c`` -> ``a.b``. Relative imports are resolved against ``module`` (the file's dotted name) when given.
    Kept on the tree like ``walk``: callers read the result and do not change it.
    """
    cache: dict[str | None, dict[str, str]] = getattr(tree, "_epigram_aliases", None) or {}
    if module in cache:
        return cache[module]
    tree._epigram_aliases = cache  # type: ignore[attr-defined]
    out: dict[str, str] = {}
    cache[module] = out
    for node in walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    out[a.asname] = a.name
                else:
                    head = a.name.split(".", 1)[0]
                    out[head] = head
        elif isinstance(node, ast.ImportFrom):
            base = resolve_from(node, module)
            if base is None:
                continue
            for a in node.names:
                if a.name != "*":
                    out[a.asname or a.name] = f"{base}.{a.name}"
    return out


def resolve_from(node: ast.ImportFrom, module: str | None, *, is_package: bool = False) -> str | None:
    """Absolute module name of a ``from ... import`` statement; None for a relative import that cannot be resolved."""
    if not node.level:
        return node.module
    if module is None:
        return None
    parts = module.split(".")
    if not is_package:
        parts = parts[:-1]  # the package that contains the module
    if node.level - 1 > len(parts) or (node.level - 1 == len(parts) and not node.module):
        return None
    if node.level > 1:
        parts = parts[: len(parts) - (node.level - 1)]
    if node.module:
        parts = [*parts, *node.module.split(".")]
    return ".".join(parts) if parts else None


def imported_modules(f: SourceFile) -> Iterator[tuple[str, int]]:
    """Every module the file imports, as (absolute dotted name, line). ``from a import b`` yields ``a.b`` (b may
    be a submodule) and ``a``."""
    if f.tree is None:
        return
    is_package = Path(f.rel).name == "__init__.py"
    for node in walk(f.tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name, node.lineno
        elif isinstance(node, ast.ImportFrom):
            base = resolve_from(node, f.module, is_package=is_package)
            if base is None:
                continue
            yield base, node.lineno
            for a in node.names:
                if a.name != "*":
                    yield f"{base}.{a.name}", node.lineno


def dotted(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """Full dotted name of a Name or Attribute chain, with the head resolved through ``aliases``."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    head = aliases.get(node.id, node.id)
    return ".".join([head, *reversed(parts)])


def matches_module(name: str, module: str) -> bool:
    """True when ``name`` is ``module`` or inside it (``openai.types`` matches ``openai``)."""
    return name == module or name.startswith(module + ".")
