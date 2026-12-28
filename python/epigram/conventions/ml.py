"""Python model classes in ``app/ml/``.

A ``provider = "python"`` model names its class with ``entry = "app.ml.<module>:<Class>"``. The class has
``load(config: dict) -> None`` and ``predict(batch: list[Any]) -> list[Any]``; epigram constructs it with no arguments
in a worker (``models/pyrunner.py``).

Three entry points, all reporting F208 when an entry cannot be imported or lacks ``load``/``predict``:

- ``load_entry(root, entry)``: imports the class for real (in the worker process, or in the server process for
  ``pool = "thread"``). Raises StartupError carrying an F208 diagnostic.
- ``check_entries(root, models)``: static check (AST only, never imports project code) for `epigram check`. Reports only
  what it can see for certain: a missing module file, a syntax error, a class that is not defined or imported, a class
  without bases that lacks a method.
- ``discover(root)``: every class under ``app/ml/`` that defines both methods, as ``app.ml.x:Class`` entries.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from epigram.diagnostics import Diagnostic
from epigram.errors import StartupError

ML_DIR = Path("app") / "ml"
REQUIRED = ("load", "predict")


@dataclass(frozen=True, slots=True)
class MlEntry:
    entry: str  # "app.ml.<module>:<Class>"
    file: str  # project-relative POSIX path
    line: int


def split_entry(entry: str) -> tuple[str, str]:
    """``"app.ml.churn:ChurnModel"`` to ``("app.ml.churn", "ChurnModel")``. Raises ValueError when malformed."""
    module, sep, cls = entry.partition(":")
    if not sep or not module or not cls or not all(p.isidentifier() for p in module.split(".")) or not cls.isidentifier():
        raise ValueError(f"expected 'module.path:ClassName', got {entry!r}")
    return module, cls


def module_file(root: Path, module: str) -> Path | None:
    """The project file of an ``app.*`` module (``app/ml/x.py`` or ``app/ml/x/__init__.py``), else None."""
    base = Path(root).joinpath(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _rel(root: Path, path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return str(path)


def _f208(message: str, *, file: str | None = None, line: int | None = None) -> Diagnostic:
    return Diagnostic.of("F208", message, file=file, line=line,
                         hint="the class needs load(config: dict) -> None and predict(batch: list) -> list")


def missing_methods(cls: type) -> list[str]:
    return [m for m in REQUIRED if not callable(getattr(cls, m, None))]


def load_entry(root: Path, entry: str) -> type:
    """Import the class named by ``entry`` with the project root on ``sys.path`` (appended, so the project cannot
    shadow installed modules). Raises StartupError with an F208 diagnostic when the module cannot be imported, the
    class is missing, it is not a class, or it lacks ``load`` or ``predict``. Error messages carry the exception type
    and message of the import failure, never model inputs."""
    root = Path(root).resolve()
    try:
        module_name, cls_name = split_entry(entry)
    except ValueError as exc:
        d = _f208(f"entry {entry!r}: {exc}")
        raise StartupError(f"F208: {d.message}", diagnostic=d) from None
    file = _rel(root, module_file(root, module_name))
    if str(root) not in sys.path:
        sys.path.append(str(root))
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        line = getattr(exc, "lineno", None) if isinstance(exc, SyntaxError) else None
        d = _f208(f"entry {entry!r} cannot be imported: {type(exc).__name__}: {exc}", file=file, line=line)
        raise StartupError(f"F208: {d.message}", diagnostic=d) from exc
    cls = getattr(module, cls_name, None)
    if cls is None or not inspect.isclass(cls):
        what = "is not defined" if cls is None else "is not a class"
        d = _f208(f"entry {entry!r}: {cls_name} {what} in {module_name}", file=file)
        raise StartupError(f"F208: {d.message}", diagnostic=d)
    missing = missing_methods(cls)
    if missing:
        d = _f208(f"entry {entry!r}: class {cls_name} lacks {' and '.join(missing)}", file=file)
        raise StartupError(f"F208: {d.message}", diagnostic=d)
    return cls


# -- static (epigram check) --------------------------------------------------------------------------------------------


def _methods(node: ast.ClassDef) -> set[str]:
    return {n.name for n in node.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}


def _plain_bases(node: ast.ClassDef) -> bool:
    """True when the class has no bases other than ``object`` (all its methods are visible in its body)."""
    return all(isinstance(b, ast.Name) and b.id == "object" for b in node.bases) and not node.keywords


def _binds(tree: ast.Module, name: str) -> bool:
    """True when module-level code may bind ``name`` some other way than a class statement (import, assignment)."""
    for node in tree.body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*" or (alias.asname or alias.name.split(".")[0]) == name:
                    return True
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(n, ast.Name) and n.id == name for t in targets for n in ast.walk(t)):
                return True
        elif isinstance(node, ast.If | ast.Try | ast.With):
            return True  # conditional definitions: not decidable statically
    return False


def check_entry(root: Path, entry: str) -> Diagnostic | None:
    """Static F208 check of one entry; None when fine or not decidable without importing."""
    try:
        module_name, cls_name = split_entry(entry)
    except ValueError as exc:
        return _f208(f"entry {entry!r}: {exc}")
    if module_name.split(".")[0] != "app":
        return None  # an installed package: only the real import can tell
    path = module_file(root, module_name)
    if path is None:
        return _f208(f"entry {entry!r} cannot be imported: no module {module_name} in the project")
    rel = _rel(root, path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError as exc:
        return _f208(f"entry {entry!r} cannot be imported: SyntaxError: {exc.msg}", file=rel, line=exc.lineno)
    except (OSError, UnicodeDecodeError) as exc:
        return _f208(f"entry {entry!r} cannot be imported: {type(exc).__name__}", file=rel)
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name]
    if not classes:
        if _binds(tree, cls_name):
            return None
        return _f208(f"entry {entry!r}: {cls_name} is not defined in {module_name}", file=rel)
    node = classes[-1]
    if not _plain_bases(node):
        return None  # inherited methods: only the real import can tell
    missing = [m for m in REQUIRED if m not in _methods(node)]
    if missing:
        return _f208(f"entry {entry!r}: class {cls_name} lacks {' and '.join(missing)}", file=rel, line=node.lineno)
    return None


def check_entries(root: Path, models: Mapping[str, Any]) -> list[Diagnostic]:
    """F208 diagnostics for every ``provider = "python"`` model (``models``: name to ModelConfig or raw dict)."""
    out = []
    for _name, m in sorted(models.items()):
        provider = m.get("provider") if isinstance(m, Mapping) else getattr(m, "provider", None)
        entry = m.get("entry") if isinstance(m, Mapping) else getattr(m, "entry", None)
        if provider != "python" or not isinstance(entry, str) or not entry:
            continue  # a missing entry is a config error (F103), reported by the config stage
        d = check_entry(root, entry)
        if d is not None:
            out.append(d)
    return out


def discover(root: Path) -> list[MlEntry]:
    """Classes under ``app/ml/`` that define both ``load`` and ``predict`` in their body (static, sorted)."""
    root = Path(root).resolve()
    ml_dir = root / ML_DIR
    if not ml_dir.is_dir():
        return []
    real = ml_dir.resolve()
    out = []
    for path in sorted(ml_dir.rglob("*.py")):
        if "__pycache__" in path.parts or not path.resolve().is_relative_to(real):
            continue
        parts = path.relative_to(root).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if not all(p.isidentifier() for p in parts):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, OSError, UnicodeDecodeError):
            continue
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and set(REQUIRED) <= _methods(node):
                out.append(MlEntry(f"{'.'.join(parts)}:{node.name}", path.relative_to(root).as_posix(), node.lineno))
    return out
