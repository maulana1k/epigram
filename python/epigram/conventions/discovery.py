"""Discover routes and services from an app directory."""

from __future__ import annotations

import importlib
import importlib.machinery
import importlib.util
import inspect
import sys
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from epigram.conventions.di import SERVICE_ATTR
from epigram.conventions.routing import HTTP_METHODS, is_route_file, path_for

# contract with the AI decorators and @cache; defined there to keep route imports light
from epigram.decorators import AI_ATTR, CACHE_ATTR
from epigram.diagnostics import Diagnostic
from epigram.errors import StartupError

SYNTHETIC_PACKAGE = "epigram_app"

# Every project root discover() has loaded in this process: `app` modules from these roots are purged on
# the next discover() (hot reload, or another project in the same process). Other `app` modules are kept.
_DISCOVERED_ROOTS: set[Path] = set()


@dataclass(frozen=True)
class RouteSpec:
    path: str
    method: str
    handler: Callable
    file: Path
    kind: Literal["plain", "chat", "generate", "embed", "predict"]
    options: dict[str, Any]


@dataclass(frozen=True)
class AppManifest:
    routes: list[RouteSpec]
    services: list[type]
    guards: list[Any] = field(default_factory=list)  # epigram.conventions.guards.GuardSpec, from app/guards/


def _py_files(directory: Path) -> list[Path]:
    """Route-like ``.py`` files under directory whose real path stays inside it (symlinks out are skipped)."""
    if not directory.is_dir():
        return []
    real_dir = directory.resolve()
    return sorted(
        f
        for f in directory.rglob("*.py")
        if is_route_file(f.relative_to(directory)) and f.resolve().is_relative_to(real_dir)
    )


def _module_dirs(module: types.ModuleType) -> list[Path]:
    """Directories a module was loaded from: its file's directory, or a package's search path."""
    try:
        dirs = [Path(p) for p in (getattr(module, "__path__", None) or [])]
    except KeyError:
        dirs = []  # a namespace package whose parent package is no longer in sys.modules
    file = getattr(module, "__file__", None)
    if file:
        dirs.append(Path(file).parent)
    return dirs


def _is_under(module: types.ModuleType, roots: set[Path]) -> bool:
    for d in _module_dirs(module):
        try:
            real = d.resolve()
        except OSError:
            continue
        if any(real.is_relative_to(r) for r in roots):
            return True
    return False


def _purge_modules(roots: set[Path]) -> None:
    # Deepest names first: a namespace package (app/guards/ without __init__.py) reads its path through its parent,
    # so the parent must still be in sys.modules when the child is checked.
    for name, module in sorted(sys.modules.items(), key=lambda kv: -kv[0].count(".")):
        ours = name == SYNTHETIC_PACKAGE or name.startswith(f"{SYNTHETIC_PACKAGE}.")
        project = (name == "app" or name.startswith("app.")) and module is not None and _is_under(module, roots)
        if ours or project:
            del sys.modules[name]


def _install_packages(app_dir: Path, routes_dir: Path, files: list[Path]) -> set[str]:
    """Synthetic packages epigram_app, epigram_app.routes and one per routes subdirectory, each with __path__ set
    to the real directory, so route files can use relative imports (``from ._helpers import x``)."""
    dirs: dict[str, Path] = {SYNTHETIC_PACKAGE: app_dir, f"{SYNTHETIC_PACKAGE}.routes": routes_dir}
    for file in files:
        parts = file.relative_to(routes_dir).parent.parts
        for i in range(1, len(parts) + 1):
            dirs[".".join([SYNTHETIC_PACKAGE, "routes", *parts[:i]])] = routes_dir.joinpath(*parts[:i])
    for name in sorted(dirs, key=lambda n: n.count(".")):
        spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
        spec.submodule_search_locations = [str(dirs[name])]
        module = importlib.util.module_from_spec(spec)
        module.__path__ = [str(dirs[name])]
        sys.modules[name] = module
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(sys.modules[parent], child, module)
    return set(dirs)


def _sync_aliases(root: Path, synthetic: set[str]) -> None:
    """Share module objects between the real names (app.x) and the synthetic names (epigram_app.x).

    A file imported once under either name is not executed again under the other: a route doing
    ``from ..services.db import Db`` gets the same class as ``from app.services.db import Db``.
    """
    roots = {root}
    for name, module in list(sys.modules.items()):
        if module is None:
            continue
        if name.startswith("app.") and _is_under(module, roots):
            other = SYNTHETIC_PACKAGE + name[len("app") :]
        elif name.startswith(f"{SYNTHETIC_PACKAGE}.") and name not in synthetic:
            other = "app" + name[len(SYNTHETIC_PACKAGE) :]
            if not all(part.isidentifier() for part in other.split(".")):
                continue
        else:
            continue
        sys.modules.setdefault(other, module)


def _rel_path(file: Path, root: Path) -> str:
    """Project-relative POSIX path for diagnostics; the path as given when it is outside the project."""
    try:
        return Path(file).resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return str(file)


def _startup_error(code: str, message: str, file: Path, root: Path) -> StartupError:
    return StartupError(message, diagnostic=Diagnostic.of(code, message, file=_rel_path(file, root)))


def _import_error(file: Path, exc: BaseException, root: Path) -> StartupError:
    line = getattr(exc, "lineno", None) if isinstance(exc, SyntaxError) else None
    detail = f"import failed: {type(exc).__name__}: {exc}"
    # The exception message names the file; the diagnostic carries it in `file`, so its message does not repeat it.
    return StartupError(f"{file}: {detail}", diagnostic=Diagnostic.of("F201", detail, file=_rel_path(file, root), line=line))


def _check_predict(name: str, handler: Callable, options: dict[str, Any], file: Path, root: Path) -> None:
    """F207: `@predict` input must be a pydantic model or `epigram.File`, output a pydantic model, and the handler's
    body parameter must be annotated with exactly `input`."""
    import typing

    from pydantic import BaseModel

    from epigram.types import File

    def bad(detail: str) -> StartupError:
        return _startup_error("F207", f"{file}: @predict route '{name}': {detail}", file, root)

    inp, out = options.get("input"), options.get("output")
    if not (inp is File or (isinstance(inp, type) and issubclass(inp, BaseModel))):
        raise bad(f"input={inp!r} is not a pydantic model or epigram.File")
    if not (isinstance(out, type) and issubclass(out, BaseModel)):
        raise bad(f"output={out!r} is not a pydantic model")
    try:
        hints = typing.get_type_hints(handler)
    except Exception:  # noqa: BLE001  (unresolvable annotations are reported by DI with F301)
        return
    hints.pop("return", None)
    bodies = [
        (p, a) for p, a in hints.items() if a is File or (isinstance(a, type) and issubclass(a, BaseModel))
    ]
    from epigram.config import Config

    bodies = [(p, a) for p, a in bodies if not (isinstance(a, type) and issubclass(a, Config))]
    if not bodies:
        raise bad(f"the handler has no parameter annotated {inp.__name__} (the input type)")
    if any(a is not inp for _, a in bodies):
        found = ", ".join(f"{p}: {getattr(a, '__name__', a)}" for p, a in bodies)
        raise bad(f"the handler annotation differs from input={inp.__name__} ({found})")


def _check_cache(name: str, handler: Callable, kind: str, file: Path, root: Path) -> None:
    """F405: `@cache` only on `@chat`, `@generate` and `@predict` routes, with valid option values."""
    raw = getattr(handler, CACHE_ATTR, None)
    if raw is None:
        return
    from epigram.runtime.cache import CacheOptionError, cache_options

    try:
        cache_options(raw, kind)
    except CacheOptionError as exc:
        raise _startup_error("F405", f"{file}: route '{name}': {exc}", file, root) from None


def _check_guards(name: str, handler: Callable, kind: str, file: Path, root: Path) -> None:
    """F406 and F212: guard decorators only on `@chat`, `@generate` and `@predict` routes, with valid options and
    valid custom guard functions. Named blocklist files are loaded here."""
    from epigram.conventions.guards import GuardOptionError, validate_route_guards

    try:
        validate_route_guards(handler, kind, root=root)
    except GuardOptionError as exc:
        raise _startup_error(exc.code, f"{file}: route '{name}': {exc}", file, root) from None


def _load_service_module(root: Path, file: Path) -> Any:
    # Services are imported under their real dotted name (app.services.x) so that class identity matches
    # `from app.services.x import X` in route modules.
    rel = file.relative_to(root).with_suffix("")
    name = ".".join(rel.parts)
    try:
        return importlib.import_module(name)
    except (Exception, SystemExit) as exc:  # a module that exits is a broken module, not the end of epigram
        raise _import_error(file, exc, root) from exc


def _load_route_module(routes_dir: Path, file: Path) -> Any:
    rel = file.relative_to(routes_dir).with_suffix("")
    name = ".".join([SYNTHETIC_PACKAGE, "routes", *rel.parts])
    existing = sys.modules.get(name)
    existing_file = getattr(existing, "__file__", None)
    if existing_file and Path(existing_file).resolve() == file.resolve():
        # Already executed: imported under its real name (app.routes.x) by an earlier module.
        return existing
    spec = importlib.util.spec_from_file_location(name, file)
    if spec is None or spec.loader is None:
        raise _startup_error("F201", f"{file}: cannot load module", file, routes_dir.parent.parent)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = name.rpartition(".")[0]
    if existing is not None and hasattr(existing, "__path__"):
        # x.py next to a directory x/: the module also stands in for the synthetic package.
        module.__path__ = list(existing.__path__)
    sys.modules[name] = module
    parent, _, child = name.rpartition(".")
    setattr(sys.modules[parent], child, module)
    try:
        spec.loader.exec_module(module)
    except (Exception, SystemExit) as exc:
        del sys.modules[name]
        raise _import_error(file, exc, routes_dir.parent.parent) from exc
    return module


def discover(root: Path) -> AppManifest:
    root = Path(root).resolve()
    app_dir = root / "app"
    routes_dir = app_dir / "routes"
    services_dir = app_dir / "services"

    _DISCOVERED_ROOTS.add(root)
    _purge_modules(_DISCOVERED_ROOTS)
    importlib.invalidate_caches()
    # Appended, not inserted first: the project must not shadow stdlib or installed modules. Roots of
    # projects discovered earlier in this process are taken off the path.
    for old in _DISCOVERED_ROOTS - {root}:
        while str(old) in sys.path:
            sys.path.remove(str(old))
    if str(root) not in sys.path:
        sys.path.append(str(root))
    shadow = sys.modules.get("app")
    if shadow is None and app_dir.is_dir():
        found = importlib.util.find_spec("app")
        if found is not None and not any(
            Path(p).resolve() == app_dir for p in (found.submodule_search_locations or [])
        ):
            raise StartupError(f"{app_dir}: another module named 'app' shadows the project ({found.origin})")
    elif shadow is not None and not _is_under(shadow, {root}):
        raise StartupError(f"{app_dir}: another module named 'app' is already imported ({shadow!r})")

    route_files = _py_files(routes_dir)
    for file in route_files:
        # Each segment becomes one module name part, so a '.' inside a segment cannot be imported.
        if any("." in seg for seg in file.relative_to(routes_dir).with_suffix("").parts):
            raise _startup_error(
                "F201",
                f"{file}: cannot import a route file whose file or directory name contains '.'; "
                "use letters, digits, '-' and '_' (and [param] brackets)",
                file,
                root,
            )
    synthetic = _install_packages(app_dir, routes_dir, route_files)

    services: list[type] = []
    for file in _py_files(services_dir):
        module = _load_service_module(root, file)
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if (
                SERVICE_ATTR in obj.__dict__
                and obj.__module__ == module.__name__
                and obj not in services
            ):
                services.append(obj)

    from epigram.conventions.guards import discover_guards

    guards = discover_guards(root)  # app/guards/ under real names (app.guards.x), before routes import them

    routes: list[RouteSpec] = []
    seen: dict[tuple[str, str], Path] = {}
    for file in route_files:
        _sync_aliases(root, synthetic)
        module = _load_route_module(routes_dir, file)
        path = path_for(file, routes_dir)
        for name, obj in inspect.getmembers(module, callable):
            meta = getattr(obj, AI_ATTR, None)
            defined_here = getattr(obj, "__module__", None) == module.__name__
            if meta is not None and defined_here and name != "post":
                raise _startup_error(
                    "F202", f"{file}: AI route '{name}' ({meta['kind']}) must be named 'post'", file, root
                )
            if name not in HTTP_METHODS or not defined_here:
                continue
            key = (path, name)
            if key in seen:
                raise _startup_error(
                    "F204", f"duplicate route {name.upper()} {path}: {seen[key]} and {file}", file, root
                )
            seen[key] = file
            if meta is not None and meta.get("kind") == "predict":
                _check_predict(name, obj, meta.get("options", {}), file, root)
            _check_cache(name, obj, meta["kind"] if meta else "plain", file, root)
            _check_guards(name, obj, meta["kind"] if meta else "plain", file, root)
            routes.append(
                RouteSpec(
                    path=path,
                    method=name,
                    handler=obj,
                    file=file,
                    kind=meta["kind"] if meta else "plain",
                    options=dict(meta.get("options", {})) if meta else {},
                )
            )
    return AppManifest(routes=routes, services=services, guards=guards)
