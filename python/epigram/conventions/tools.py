"""Discover tools in ``app/tools/`` (diagnostic F215).

Every ``.py`` file under ``app/tools/`` whose path has no segment starting with ``_`` or ``.`` is imported under its real
dotted name, like job files. Each function marked ``@tool`` and defined in that module becomes a `ToolDef`. Parameters are
injected by the rules of route handlers (`Container.plan_handler`); every other parameter is one the model fills in.

Run after ``epigram.conventions.discovery.discover`` and after the services are registered in the container.
"""

from __future__ import annotations

import dataclasses
import importlib
import inspect
import math
import re
import sys
import typing
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from epigram.conventions.di import CONTEXT_TYPES, Container, _is_marked, _shutdown_all, port_name
from epigram.conventions.discovery import SYNTHETIC_PACKAGE, _py_files
from epigram.conventions.jobs import _ensure_package, _rel
from epigram.diagnostics import Diagnostic, visible
from epigram.errors import StartupError
from epigram.models.toolcalls import ToolSpec
from epigram.tools import TOOL_ATTR

TOOLS_DIR = Path("app") / "tools"
_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")  # what both hosted APIs accept
_MAX_ERRORS = 10  # argument problems told to the model at once
_MAX_FIELD = 100  # characters of a field name, which the model may have made up


@dataclass(frozen=True, eq=False)
class ToolDef:
    name: str
    description: str
    writes: bool
    timeout_s: float
    file: Path
    parameters: dict[str, Any]  # JSON Schema of the arguments the model fills in
    handler: Callable[..., Any]
    _arguments: Any = field(repr=False)  # pydantic TypeAdapter of the same arguments
    _fields: frozenset[str] = field(repr=False)
    _injected: dict[str, tuple[str, Any]] = field(repr=False)  # parameter -> ("ctx" | "config" | "service", class)
    _container: Container = field(repr=False)

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(self.name, self.description, self.parameters)

    def validate(self, arguments: str) -> dict[str, Any]:
        """The arguments of a call from its JSON text. Raises ValueError with a message for the model: it names the
        field and the problem, and never repeats a value."""
        from pydantic import ValidationError

        try:
            return self._arguments.validate_json(arguments, strict=True)
        except ValidationError as exc:
            message = _problems(exc)
        except Exception:  # noqa: BLE001  (a validator of the app that broke: its text is not for the model)
            message = "the arguments could not be checked"
        raise ValueError(message) from None

    async def call(self, ctx: Any, args: dict[str, Any]) -> str:
        """Run the tool with `args` from `validate`, and return its result as text."""
        if unknown := sorted(set(args) - self._fields):
            raise ValueError("; ".join(f"{_shown(name)}: unknown argument" for name in unknown[:_MAX_ERRORS]))
        scoped: dict[type, Any] = {}
        created: list[Any] = []
        try:
            kwargs = dict(args)
            for name, (kind, cls) in self._injected.items():
                if kind == "ctx":
                    kwargs[name] = ctx
                elif kind == "config":
                    kwargs[name] = self._container.config
                else:
                    kwargs[name] = await self._container._resolve_service(cls, ctx, scoped, created)
            return _text(await self.handler(**kwargs))
        finally:
            await _shutdown_all(created)


def _shown(name: Any) -> str:
    text = str(name)
    return visible(text if len(text) <= _MAX_FIELD else text[:_MAX_FIELD] + "...", keep="")


def _problems(exc: Any) -> str:
    errors = exc.errors(include_input=False, include_context=False, include_url=False)
    parts = []
    for e in errors[:_MAX_ERRORS]:
        where = ".".join(_shown(x) for x in e["loc"][:_MAX_ERRORS])
        what = "unknown argument" if e["type"] == "extra_forbidden" else e["msg"]
        parts.append(f"{where}: {what}" if where else f"the arguments must be a JSON object: {what}")
    if len(errors) > _MAX_ERRORS:
        parts.append(f"and {len(errors) - _MAX_ERRORS} more")
    return "; ".join(parts)


def _text(result: Any) -> str:
    if isinstance(result, str):
        return str.__str__(result)  # the plain text, also of a str Enum
    from pydantic_core import to_json

    return to_json(result, inf_nan_mode="null").decode("utf-8")


# -- startup -------------------------------------------------------------------------------------------------------
class _Problem(Exception):
    """What is wrong with one tool; `_define` adds its name, file and line."""


def _f215(message: str, file: Path, root: Path, line: int | None = None) -> StartupError:
    at = f"{file}:{line}" if line else str(file)
    return StartupError(f"{at}: {message}", diagnostic=Diagnostic.of("F215", message, file=_rel(file, root), line=line))


def _line(fn: Any) -> int | None:
    code = getattr(inspect.unwrap(fn), "__code__", None)
    if code is not None:
        return code.co_firstlineno  # of the first decorator
    try:
        return inspect.getsourcelines(fn)[1]
    except (OSError, TypeError):
        return None


def _import_line(exc: BaseException, file: Path) -> int | None:
    """The line of `file` that failed: of the syntax error, or the last one of the file in the traceback."""
    def same(name: str | None) -> bool:
        return name is not None and Path(name).resolve() == file.resolve()

    if isinstance(exc, SyntaxError) and same(exc.filename):
        return exc.lineno
    line, tb = None, exc.__traceback__
    while tb is not None:
        if same(tb.tb_frame.f_code.co_filename):
            line = tb.tb_lineno
        tb = tb.tb_next
    return line


def _timeout(value: Any) -> float:
    from epigram.runtime.cache import parse_duration

    try:
        seconds = parse_duration(value)
        if math.isfinite(seconds):
            return seconds
    except (ValueError, OverflowError):
        pass
    shown = repr(value)
    raise _Problem(f"timeout must be a duration such as '10s' or '2m'; got {shown[:40]}")


def _never_from_model(ann: Any) -> bool:
    """True when `ann` is, or holds, something epigram injects."""
    from epigram.config import Config

    if isinstance(ann, type) and (
        ann in CONTEXT_TYPES or _is_marked(ann) or port_name(ann) is not None or issubclass(ann, Config)
    ):
        return True
    return any(_never_from_model(a) for a in typing.get_args(ann))


def _parameters(fn: Callable[..., Any], file: Path, container: Container) -> tuple[dict[str, Any], dict[str, Any]]:
    """`({parameter: annotation}, {parameter: (kind, class)})`: those the model fills in and those injected."""
    from pydantic import TypeAdapter
    from pydantic.fields import FieldInfo

    from epigram.config import Config

    try:
        hints = typing.get_type_hints(fn, include_extras=True)
    except Exception as exc:  # noqa: BLE001  (an annotation that does not resolve)
        raise _Problem(f"cannot resolve the annotations: {type(exc).__name__}: {exc}") from None
    fields: dict[str, Any] = {}
    injected: dict[str, Any] = {}
    for name, param in inspect.signature(fn).parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            raise _Problem(f"parameter '{name}': *args and **kwargs are not allowed")
        if param.kind is param.POSITIONAL_ONLY:
            raise _Problem(f"parameter '{name}' is positional-only; arguments are passed by name")
        if name not in hints:
            raise _Problem(f"parameter '{name}' needs a type annotation")
        hint = hints[name]
        base = typing.get_args(hint)[0] if typing.get_origin(hint) is typing.Annotated else hint
        cls = container._adapter(base, str(file), f"tool '{fn.__name__}' parameter '{name}'")
        if isinstance(cls, type) and cls in CONTEXT_TYPES:
            injected[name] = ("ctx", None)
        elif container._is_service(cls):
            container._service_plan(cls)
            injected[name] = ("service", cls)
        elif isinstance(cls, type) and issubclass(cls, Config):
            injected[name] = ("config", None)
        elif _never_from_model(cls):
            raise _Problem(
                f"parameter '{name}' cannot be injected as {hint!r}: annotate it with exactly Context, Config, a port or a "
                "@service class from app/services/"
            )
        elif isinstance(param.default, FieldInfo):
            raise _Problem(f"parameter '{name}' has Field(...) as its default: write Annotated[<type>, Field(...)] instead")
        else:
            try:
                TypeAdapter(hint).json_schema()
            except Exception as exc:  # noqa: BLE001  (pydantic cannot describe this type)
                raise _Problem(
                    f"parameter '{name}': {hint!r} is not a type pydantic can describe to a model ({type(exc).__name__})"
                ) from None
            fields[name] = hint
    return fields, injected


def _arguments(fn: Callable[..., Any], fields: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """The pydantic adapter for the arguments, and their JSON Schema. A parameter with a default may be left out: the
    function then uses its own default."""
    from typing import NotRequired

    from pydantic import TypeAdapter
    from pydantic_core import to_jsonable_python
    from typing_extensions import TypedDict

    params = inspect.signature(fn).parameters
    optional = {n for n in fields if params[n].default is not inspect.Parameter.empty}
    shape: Any = TypedDict(fn.__name__, {n: NotRequired[t] if n in optional else t for n, t in fields.items()})
    shape.__pydantic_config__ = {"extra": "forbid", "strict": True, "allow_inf_nan": False}
    adapter = TypeAdapter(shape)
    schema = adapter.json_schema()
    schema.pop("title", None)
    schema.setdefault("properties", {})
    for name in optional & set(schema["properties"]):
        try:
            schema["properties"][name].setdefault("default", to_jsonable_python(params[name].default))
        except Exception:  # noqa: BLE001, S110  (a default that JSON cannot show is only left out of the schema)
            pass
    return adapter, schema


def _define(fn: Any, meta: dict[str, Any], file: Path, root: Path, container: Container) -> ToolDef:
    name = getattr(fn, "__name__", type(fn).__name__)
    line = _line(fn)
    try:
        if not inspect.iscoroutinefunction(fn):
            raise _Problem("a tool must be an 'async def' function that returns its result")
        if _NAME.fullmatch(name) is None:
            raise _Problem("the function name is the tool name: use 1 to 64 letters, digits and '_' (ASCII)")
        if not isinstance(meta.get("writes"), bool):
            raise _Problem("say whether the tool changes data: @tool(writes=True or writes=False)")
        timeout_s = _timeout(meta.get("timeout"))
        description = inspect.cleandoc(fn.__doc__ or "").strip()
        if not description:
            raise _Problem("a tool needs a docstring: it is the description the model reads")
        fields, injected = _parameters(fn, file, container)
        try:
            adapter, schema = _arguments(fn, fields)
        except Exception as exc:  # noqa: BLE001  (types that only fail together)
            raise _Problem(f"pydantic cannot describe the parameters: {type(exc).__name__}: {exc}") from None
    except _Problem as exc:
        raise _f215(f"tool '{name}': {exc}", file, root, line) from None
    except StartupError as exc:  # from the container: a port without an adapter, a bad service
        d = exc.diagnostic
        if d is not None and d.line is None and d.file == _rel(file, root):
            exc.diagnostic = dataclasses.replace(d, line=line)
        raise
    return ToolDef(name, description, meta["writes"], timeout_s, file, schema, fn, adapter, frozenset(fields), injected,
                   container)


def _load(file: Path, root: Path) -> Any:
    parts = file.relative_to(root).with_suffix("").parts
    if not all(p.isidentifier() for p in parts):
        raise _f215("cannot import a tool file whose path is not a Python identifier", file, root)
    try:
        importlib.import_module("app")
        _ensure_package(root, parts[:-1])
        return importlib.import_module(".".join(parts))
    except (Exception, SystemExit) as exc:
        line = _import_line(exc, file)
        raise _f215(f"import failed: {type(exc).__name__}: {exc}", file, root, line) from exc


def collect_tools(root: Path, container: Container) -> tuple[dict[str, ToolDef], list[StartupError]]:
    """Every good tool by name, and the error of every bad one (for `epigram check`)."""
    root = Path(root).resolve()
    out: dict[str, ToolDef] = {}
    errors: list[StartupError] = []
    files = _py_files(root / TOOLS_DIR)
    for file in files:
        # A route's `from ..tools.x import y` loaded the file under the synthetic name: use that module, so that the
        # function the route holds is the one registered here.
        name = ".".join(file.relative_to(root).with_suffix("").parts)
        if (loaded := sys.modules.get(SYNTHETIC_PACKAGE + name[len("app"):])) is not None:
            sys.modules.setdefault(name, loaded)
    for file in files:
        try:
            module = _load(file, root)
        except StartupError as exc:
            errors.append(exc)
            continue
        seen: set[int] = set()  # a second name for the same function is not a second tool
        for obj in list(vars(module).values()):
            meta = getattr(obj, TOOL_ATTR, None)
            if not isinstance(meta, dict) or getattr(obj, "__module__", None) != module.__name__ or id(obj) in seen:
                continue
            seen.add(id(obj))
            try:
                found = _define(obj, meta, file, root, container)
                if found.name in out:
                    first = _rel(out[found.name].file, root)
                    raise _f215(f"duplicate tool name '{found.name}', already used in {first}", file, root, _line(obj))
                out[found.name] = found
            except StartupError as exc:
                errors.append(exc)
    return dict(sorted(out.items())), errors


def discover_tools(root: Path, container: Container) -> dict[str, ToolDef]:
    """The project's tools by name. Raises the first StartupError."""
    tools, errors = collect_tools(root, container)
    if errors:
        raise errors[0]
    return tools
