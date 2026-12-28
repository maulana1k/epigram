"""Discover jobs in ``app/jobs/`` (diagnostic F206).

Every ``.py`` file under ``app/jobs/`` whose path has no segment starting with ``_`` or ``.`` is imported under its
real dotted name (``app.jobs.<module>``), like services. Each function decorated with ``@job`` and defined in that
module becomes a `JobSpec`. F206 (StartupError) for an import error, a duplicate job name, or a bad handler signature:
the handler must be ``async def`` with exactly two parameters, the `Job` first (unannotated or annotated ``Job``)
and the typed payload second (an annotation pydantic can validate).

Run after ``epigram.conventions.discovery.discover`` (which puts the project root on ``sys.path`` and clears modules
of an earlier load).
"""

from __future__ import annotations

import importlib
import inspect
import typing
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from epigram.conventions.routing import is_route_file
from epigram.diagnostics import Diagnostic
from epigram.errors import StartupError
from epigram.jobs import JOB_ATTR, Job

JOBS_DIR = Path("app") / "jobs"


@dataclass(frozen=True)
class JobSpec:
    name: str
    handler: Callable[..., Any]
    file: Path
    concurrency: int
    retries: int
    payload_type: Any
    adapter: Any  # pydantic TypeAdapter for payload_type


def _rel(file: Path, root: Path) -> str:
    try:
        return Path(file).resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return str(file)


def _f206(message: str, file: Path, root: Path, line: int | None = None) -> StartupError:
    return StartupError(message, diagnostic=Diagnostic.of("F206", message, file=_rel(file, root), line=line))


def job_files(root: Path) -> list[Path]:
    jobs_dir = Path(root) / JOBS_DIR
    if not jobs_dir.is_dir():
        return []
    real = jobs_dir.resolve()
    return sorted(
        f
        for f in jobs_dir.rglob("*.py")
        if is_route_file(f.relative_to(jobs_dir)) and f.resolve().is_relative_to(real)
    )


def _check_signature(fn: Callable[..., Any], name: str, file: Path, root: Path) -> Any:
    label = f"{file}: job {name!r} ({getattr(fn, '__name__', fn)})"
    try:
        line = inspect.getsourcelines(fn)[1]
    except (OSError, TypeError):
        line = None
    if not inspect.iscoroutinefunction(fn):
        raise _f206(f"{label}: the handler must be 'async def'", file, root, line)
    params = list(inspect.signature(fn).parameters.values())
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    if len(params) != 2 or any(p.kind not in positional for p in params):
        raise _f206(
            f"{label}: the handler takes exactly two parameters, (job: Job, payload: <type>); got {len(params)}",
            file, root, line,
        )
    try:
        hints = typing.get_type_hints(fn)
    except Exception as exc:  # noqa: BLE001  (unresolvable annotation)
        raise _f206(f"{label}: cannot resolve the annotations: {type(exc).__name__}: {exc}", file, root, line) from None
    first, second = params
    if first.name in hints and hints[first.name] is not Job:
        raise _f206(f"{label}: the first parameter '{first.name}' must be the Job (annotate it Job or leave it)", file,
                    root, line)
    if second.name not in hints:
        raise _f206(f"{label}: the payload parameter '{second.name}' needs a type annotation", file, root, line)
    payload_type = hints[second.name]
    from pydantic import TypeAdapter

    try:
        adapter = TypeAdapter(payload_type)
        adapter.json_schema()
    except Exception as exc:  # noqa: BLE001  (pydantic cannot validate this type)
        raise _f206(
            f"{label}: payload annotation {payload_type!r} is not a type pydantic can validate: {type(exc).__name__}",
            file, root, line,
        ) from None
    if (lost := _lost_in_json(adapter.core_schema)) is not None:
        raise _f206(
            f"{label}: the payload type holds {lost}. A job payload is stored as JSON, which would lose the value: "
            "store it elsewhere and send a reference to it",
            file, root, line,
        )
    return payload_type, adapter


def _lost_in_json(schema: Any) -> str | None:
    """What a type hides from its JSON: a pydantic secret is stored as asterisks, an excluded field not at all."""
    todo = [schema]
    while todo:
        node = todo.pop()
        if isinstance(node, dict):
            if node.get("serialization_exclude"):
                return "a field with exclude=True"
            how = node.get("serialization")
            fn = how.get("function") if isinstance(how, dict) else None
            if getattr(fn, "__module__", None) == "pydantic.types" and fn.__name__.startswith("_serialize_secret"):
                return "a Secret value (SecretStr, SecretBytes or Secret)"
            node = [v for k, v in node.items() if k not in ("metadata", "serialization")]
        todo += [v for v in node if isinstance(v, (dict, list, tuple))]
    return None


def _ensure_package(root: Path, parts: tuple[str, ...]) -> None:
    """Make ``app.jobs`` (and each subpackage of a job file) importable as a regular package with a plain list
    ``__path__`` even without ``__init__.py``: a namespace package recomputes its path from its parent and breaks
    when discovery drops ``app`` modules for a reload."""
    import importlib.machinery
    import importlib.util
    import sys

    for i in range(2, len(parts) + 1):
        name = ".".join(parts[:i])
        directory = root.joinpath(*parts[:i])
        if name in sys.modules or (directory / "__init__.py").is_file():
            continue
        spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
        spec.submodule_search_locations = [str(directory)]
        module = importlib.util.module_from_spec(spec)
        module.__path__ = [str(directory)]
        sys.modules[name] = module
        parent = sys.modules.get(".".join(parts[: i - 1]))
        if parent is not None:
            setattr(parent, parts[i - 1], module)


def discover_jobs(root: Path) -> dict[str, JobSpec]:
    root = Path(root).resolve()
    out: dict[str, JobSpec] = {}
    for file in job_files(root):
        rel = file.relative_to(root).with_suffix("")
        parts = rel.parts[:-1] if rel.parts[-1] == "__init__" else rel.parts
        if not all(p.isidentifier() for p in parts):
            raise _f206(f"{file}: cannot import a job file whose path is not a Python identifier", file, root)
        module_name = ".".join(parts)
        try:
            importlib.import_module("app")
            _ensure_package(root, tuple(file.relative_to(root).parent.parts))
            module = importlib.import_module(module_name)
        except (Exception, SystemExit) as exc:
            line = getattr(exc, "lineno", None) if isinstance(exc, SyntaxError) else None
            raise _f206(f"{file}: import failed: {type(exc).__name__}: {exc}", file, root, line) from exc
        for _, obj in inspect.getmembers(module, callable):
            meta = getattr(obj, JOB_ATTR, None)
            if meta is None or getattr(obj, "__module__", None) != module.__name__:
                continue
            name = meta["name"]
            if name in out:
                raise _f206(f"duplicate job name {name!r}: {out[name].file} and {file}", file, root)
            payload_type, adapter = _check_signature(obj, name, file, root)
            out[name] = JobSpec(name, obj, file, meta["concurrency"], meta["retries"], payload_type, adapter)
    return dict(sorted(out.items()))
