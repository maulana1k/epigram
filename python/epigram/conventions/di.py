"""Dependency injection container."""

from __future__ import annotations

import importlib
import inspect
import logging
import re
import typing
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from epigram.errors import HTTPError, StartupError

# `@service` is imported by every route file that declares a service, so this module stays light (decision A16): pydantic
# and epigram.config are imported where a plan is built (startup), not at import time.
if typing.TYPE_CHECKING:  # pragma: no cover
    from starlette.requests import Request

    from epigram.config import Config
    from epigram.context import Context

log = logging.getLogger("epigram.di")

SERVICE_ATTR = "__epigram_service__"
CLEANUPS_ATTR = "epigram_cleanups"

# epigram/context.py registers the Context class here; a parameter whose annotation is in this
# set is resolved as the request context.
CONTEXT_TYPES: set[type] = set()

_INT_PATH = re.compile(r"-?[0-9]+")  # ASCII digits only: int() alone also takes " 5", "1_0" and other scripts' digits


def _is_marked(cls: Any) -> bool:
    # Only the class itself counts: a subclass of a service is not a service unless decorated too.
    return isinstance(cls, type) and SERVICE_ATTR in cls.__dict__


# Ports (decision A21): a `typing.Protocol` class in app/ports/<port>.py. A parameter annotated with one receives the
# adapter chosen in epigram.toml, `[adapters] <port> = "<impl>"`: the one @service class in app/adapters/<port>/<impl>.py.
PORT_PACKAGES = ("app.ports.", "epigram_app.ports.")


def port_name(ann: Any) -> str | None:
    """The port a Protocol class belongs to (`tickets` for a class in app/ports/tickets.py), else None."""
    if not (isinstance(ann, type) and getattr(ann, "_is_protocol", False)):
        return None
    module = getattr(ann, "__module__", "") or ""
    for prefix in PORT_PACKAGES:
        if module.startswith(prefix):
            return module[len(prefix):].split(".")[0]
    return None


def _to_int(raw: str) -> int:
    if not isinstance(raw, str) or _INT_PATH.fullmatch(raw) is None:
        raise ValueError(raw)
    return int(raw)


def service(cls: type | None = None, *, scope: Literal["singleton", "request"] = "singleton"):
    """Mark a class as an injectable service. ``@service`` or ``@service(scope="request")``."""
    if scope not in ("singleton", "request"):
        raise ValueError(f"unknown service scope {scope!r}")

    def mark(c: type) -> type:
        setattr(c, SERVICE_ATTR, scope)
        return c

    return mark(cls) if cls is not None else mark


def _where(obj: Any) -> str:
    try:
        return str(inspect.getsourcefile(inspect.unwrap(obj)) or "<unknown>")
    except (TypeError, OSError):
        return "<unknown>"


def _error(code: str, message: str, where: str, root: Path | None = None) -> StartupError:
    """A StartupError with a diagnostic; ``where`` is the file path (or "<unknown>") the message starts with."""
    from epigram.diagnostics import Diagnostic

    file: str | None = None
    if where != "<unknown>":
        file = where
        if root is not None:
            try:
                file = Path(where).resolve().relative_to(Path(root).resolve()).as_posix()
            except (ValueError, OSError):
                pass
    return StartupError(message, diagnostic=Diagnostic.of(code, message, file=file))


def _hints(fn: Callable, where: str, label: str, root: Path | None = None) -> dict[str, Any]:
    try:
        return typing.get_type_hints(fn)
    except Exception as exc:
        raise _error("F301", f"{where}: cannot resolve type annotations of {label}: {exc}", where, root) from exc


class _Step:
    __slots__ = ("arg", "kind", "name")

    def __init__(self, kind: str, name: str, arg: Any = None):
        self.kind, self.name, self.arg = kind, name, arg


class _ServicePlan:
    def __init__(self, cls: type, steps: list[_Step]):
        self.cls, self.steps = cls, steps
        self.deps = [s.arg for s in steps if s.kind == "service"]


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


async def _call_hook(obj: Any, name: str) -> None:
    hook = getattr(obj, name, None)
    if callable(hook):
        await _maybe_await(hook())


class Container:
    def __init__(self, config: Config):
        self.config = config
        self._registry: list[type] = []
        self._plans: dict[type, _ServicePlan] = {}
        self._singletons: dict[type, Any] = {}
        self._started: list[type] = []
        self._is_started = False
        self._ports: dict[type, type] = {}  # port Protocol -> chosen adapter class

    # -- registration -------------------------------------------------
    def register(self, cls: type) -> None:
        if not _is_marked(cls):
            where = _where(cls)
            raise _error("F301", f"{where}: {cls.__name__} is not decorated with @service", where, self._root)
        if cls not in self._registry:
            self._registry.append(cls)

    @property
    def _root(self) -> Path | None:
        return getattr(self.config, "root", None)

    def _scope(self, cls: type) -> str:
        return cls.__dict__[SERVICE_ATTR]

    def _is_service(self, ann: Any) -> bool:
        return isinstance(ann, type) and ann in self._registry

    def _adapter(self, ann: Any, where: str, label: str) -> Any:
        """`ann`, or the adapter class chosen for it when it is a port. Registers the adapter as a service."""
        port = port_name(ann)
        if port is None:
            return ann
        if ann in self._ports:
            return self._ports[ann]
        impl = (getattr(self.config, "adapters", None) or {}).get(port)
        if impl is None:
            raise _error(
                "F301",
                f"{where}: {label} needs the port {ann.__name__} (app/ports/{port}.py), which has no adapter; choose "
                f'one in epigram.toml: [adapters] {port} = "<impl>" for the file app/adapters/{port}/<impl>.py',
                where, self._root,
            )
        file = f"app/adapters/{port}/{impl}.py"
        at = str(Path(self._root) / file) if self._root is not None else file  # diagnostics hold it relative
        name = f"app.adapters.{port}.{impl}"
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name is not None and name.startswith(exc.name):
                raise _error(
                    "F301", f"{where}: {label}: [adapters] {port} = {impl!r} in epigram.toml, but {file} does not exist",
                    where, self._root,
                ) from None
            raise _error("F201", f"{file}: import failed: {type(exc).__name__}: {exc}", at, self._root) from exc
        except (Exception, SystemExit) as exc:
            raise _error("F201", f"{file}: import failed: {type(exc).__name__}: {exc}", at, self._root) from exc
        found = [
            obj for obj in vars(module).values()
            if _is_marked(obj) and obj.__module__ == module.__name__
        ]
        if len(found) != 1:
            raise _error(
                "F301",
                f"{file}: an adapter file defines exactly one @service class (found {len(found)}) for {label}",
                at, self._root,
            )
        self.register(found[0])
        self._ports[ann] = found[0]
        return found[0]

    # -- planning -----------------------------------------------------
    def _service_plan(self, cls: type, stack: tuple[type, ...] = ()) -> _ServicePlan:
        if cls in stack:
            cyc = [*stack[stack.index(cls):], cls]
            raise _error(
                "F302",
                "dependency cycle: " + " -> ".join(c.__name__ for c in cyc) + f" ({_where(cls)})",
                _where(cls),
                self._root,
            )
        if cls in self._plans:
            return self._plans[cls]
        where = _where(cls)
        init = cls.__init__
        steps: list[_Step] = []
        if init is not object.__init__:
            hints = _hints(init, where, f"{cls.__name__}.__init__", self._root)
            sig = inspect.signature(init)
            for pname, param in list(sig.parameters.items())[1:]:
                if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                    raise _error(
                        "F301", f"{where}: {cls.__name__}.__init__ parameter '{pname}': *args/**kwargs not allowed",
                        where, self._root,
                    )
                ann = hints.get(pname)
                step = self._resolve_service_param(cls, pname, ann, where)
                steps.append(step)
        plan = _ServicePlan(cls, steps)
        for dep in plan.deps:
            self._service_plan(dep, (*stack, cls))
            if self._scope(cls) == "singleton" and self._scope(dep) == "request":
                raise _error(
                    "F303", f"{where}: singleton {cls.__name__} cannot depend on request-scoped {dep.__name__}",
                    where, self._root,
                )
        self._plans[cls] = plan
        return plan

    def _resolve_service_param(self, cls: type, pname: str, ann: Any, where: str) -> _Step:
        from epigram.config import Config

        if isinstance(ann, type) and ann in CONTEXT_TYPES:
            if self._scope(cls) != "request":
                raise _error(
                    "F303",
                    f"{where}: {cls.__name__}.__init__ parameter '{pname}': only request-scoped services can take Context",
                    where, self._root,
                )
            return _Step("ctx", pname)
        ann = self._adapter(ann, where, f"{cls.__name__}.__init__ parameter '{pname}'")
        if self._is_service(ann):
            return _Step("service", pname, ann)
        if isinstance(ann, type) and issubclass(ann, Config):
            return _Step("config", pname)
        raise _error(
            "F301",
            f"{where}: {cls.__name__}.__init__ parameter '{pname}' cannot be resolved "
            f"(annotation {ann!r} is not Context, a @service class or Config)",
            where, self._root,
        )

    def plan_handler(self, handler: Callable, path_params: set[str], file: Path) -> CallPlan:
        from pydantic import BaseModel

        from epigram.config import Config
        from epigram.types import File  # the body of a @predict(input=File) route

        label = f"handler '{getattr(handler, '__name__', repr(handler))}'"
        where = str(file)
        hints = _hints(handler, where, label, self._root)
        sig = inspect.signature(handler)
        steps: list[_Step] = []
        body_param: str | None = None
        for pname, param in sig.parameters.items():
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                raise _error("F301", f"{where}: {label} parameter '{pname}': *args/**kwargs not allowed", where, self._root)
            ann = self._adapter(hints.get(pname), where, f"{label} parameter '{pname}'")
            if isinstance(ann, type) and ann in CONTEXT_TYPES:
                steps.append(_Step("ctx", pname))
            elif ann is File or (isinstance(ann, type) and issubclass(ann, BaseModel) and not issubclass(ann, Config)):
                if body_param is not None:
                    raise _error(
                        "F301", f"{where}: {label} declares more than one body parameter ('{body_param}' and '{pname}')",
                        where, self._root,
                    )
                body_param = pname
                steps.append(_Step("body", pname))
            elif self._is_service(ann):
                self._service_plan(ann)
                steps.append(_Step("service", pname, ann))
            elif isinstance(ann, type) and issubclass(ann, Config):
                steps.append(_Step("config", pname))
            elif pname in path_params:
                if ann is None or ann is str:
                    steps.append(_Step("path", pname, str))
                elif ann is int:
                    steps.append(_Step("path", pname, _to_int))
                else:
                    raise _error(
                        "F301", f"{where}: {label} path parameter '{pname}' must be annotated str or int, got {ann!r}",
                        where, self._root,
                    )
            else:
                raise _error(
                    "F301",
                    f"{where}: {label} parameter '{pname}' cannot be resolved "
                    f"(annotation {ann!r}; not Context, a body model, a @service class, Config or a path segment)",
                    where, self._root,
                )
        missing = sorted(path_params - {step.name for step in steps if step.kind == "path"})
        if missing:
            names = ", ".join(f"'{m}'" for m in missing)
            raise _error(
                "F203",
                f"{where}: {label} does not take the path parameter(s) {names} of its route; "
                f"add them to the handler, typed str or int",
                where, self._root,
            )
        return CallPlan(self, handler, steps)

    # -- lifecycle ----------------------------------------------------
    async def startup(self) -> None:
        """Construct singletons in dependency order and run their startup(). A second call is a no-op.

        An exception from a singleton's __init__ or startup() becomes a StartupError naming the class and
        its file; singletons already started are shut down first.
        """
        if self._is_started:
            return
        for cls in self._registry:
            self._service_plan(cls)  # validates every service, raises on cycles
        order: list[type] = []

        def visit(c: type) -> None:
            if c in order:
                return
            for dep in self._plans[c].deps:
                visit(dep)
            order.append(c)

        for cls in self._registry:
            if self._scope(cls) == "singleton":
                visit(cls)
        for cls in order:
            stage = "__init__"
            try:
                inst = self._construct(cls, {}, None)
                self._singletons[cls] = inst
                stage = "startup()"
                await _call_hook(inst, "startup")
            except Exception as exc:
                await self.shutdown()
                raise StartupError(
                    f"{_where(cls)}: {cls.__name__}.{stage} failed: {type(exc).__name__}: {exc}"
                ) from exc
            self._started.append(cls)
        self._is_started = True

    async def shutdown(self) -> None:
        for cls in reversed(self._started):
            inst = self._singletons.get(cls)
            try:
                await _call_hook(inst, "shutdown")
            except Exception:
                log.exception("shutdown of %s failed", cls.__name__)
        self._started.clear()
        self._singletons.clear()
        self._is_started = False

    # -- instantiation ------------------------------------------------
    def _construct(self, cls: type, scoped: dict[type, Any], ctx: Any) -> Any:
        kwargs: dict[str, Any] = {}
        for step in self._plans[cls].steps:
            if step.kind == "ctx":
                kwargs[step.name] = ctx
            elif step.kind == "config":
                kwargs[step.name] = self.config
            else:
                dep = step.arg
                kwargs[step.name] = self._singletons[dep] if self._scope(dep) == "singleton" else scoped[dep]
        return cls(**kwargs)

    async def _resolve_service(self, cls: type, ctx: Any, scoped: dict[type, Any], cleanups: list) -> Any:
        if self._scope(cls) == "singleton":
            if cls not in self._singletons:
                raise StartupError(f"{cls.__name__} requested before Container.startup()")
            return self._singletons[cls]
        if cls in scoped:
            return scoped[cls]
        for dep in self._plans[cls].deps:
            await self._resolve_service(dep, ctx, scoped, cleanups)
        inst = self._construct(cls, scoped, ctx)
        scoped[cls] = inst
        await _call_hook(inst, "startup")
        cleanups.append(inst)
        return inst


async def _shutdown_all(instances: list) -> None:
    for inst in reversed(instances):
        try:
            await _call_hook(inst, "shutdown")
        except Exception:
            log.exception("shutdown of request-scoped %s failed", type(inst).__name__)


class CallPlan:
    def __init__(self, container: Container, handler: Callable, steps: list[_Step]):
        self.container, self.handler, self.steps = container, handler, steps

    async def call(self, request: Request, ctx: Context, body: Any | None) -> Any:
        """Resolve arguments and invoke the handler.

        Request-scoped services created here are shut down by ``run_cleanups(request)``, which the
        pipeline must await after the response has finished. If the handler raises, they are shut
        down immediately.
        """
        scoped: dict[type, Any] = {}
        created: list = []
        kwargs: dict[str, Any] = {}
        try:
            for step in self.steps:
                if step.kind == "ctx":
                    kwargs[step.name] = ctx
                elif step.kind == "body":
                    kwargs[step.name] = body
                elif step.kind == "config":
                    kwargs[step.name] = self.container.config
                elif step.kind == "service":
                    kwargs[step.name] = await self.container._resolve_service(step.arg, ctx, scoped, created)
                else:
                    raw = request.path_params[step.name]
                    try:
                        kwargs[step.name] = step.arg(raw)
                    except (TypeError, ValueError):
                        kind = "int" if step.arg is _to_int else step.arg.__name__
                        raise HTTPError(
                            422, "invalid_request", f"path parameter '{step.name}' must be {kind}"
                        ) from None
            result = await _maybe_await(self.handler(**kwargs))
        except BaseException:
            await _shutdown_all(created)
            raise
        if created:
            existing = getattr(request.state, CLEANUPS_ATTR, None)
            if existing is None:
                existing = []
                setattr(request.state, CLEANUPS_ATTR, existing)
            existing.extend(created)
        return result


async def run_cleanups(request: Request) -> None:
    """Shut down the request-scoped services created for ``request`` (reverse creation order)."""
    created = getattr(request.state, CLEANUPS_ATTR, None) or []
    setattr(request.state, CLEANUPS_ATTR, [])
    await _shutdown_all(created)
