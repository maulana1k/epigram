"""Guard conventions: ``app/guards/`` discovery (F212), validation of the guard
decorators on routes (F406, F212), the F409 warning, and the resolved per-route guard settings the pipeline runs.

``app/guards/``: every ``.py`` file whose path has no segment starting with ``_`` or ``.`` is imported under its real
dotted name (``app.guards.<module>``), like services, so a route that imports a guard gets the same function. Every
public (no leading ``_``) function defined in such a module is a custom guard and must be ``async def`` with exactly
two positional parameters ``(text, ctx)``, returning `GuardResult` when annotated. An import error or a bad guard is
F212.

Route decorators: ``guard.input``, ``guard.output`` and ``guard.custom`` only on ``@chat``, ``@generate`` and
``@predict`` routes; a bad option value, a repeated ``guard.input``/``guard.output``, a blocklist that cannot be
loaded, a bad ``on_fail``, ``schema`` on a ``@predict`` route or an unknown fallback model (checked when a config
is given) is F406; ``moderation`` without a ``[guard.classifier]``, or naming a category it cannot detect on that side,
is F410; a custom guard function that is not ``async def (text, ctx)`` is F212.

Defaults (decision R4): a guardable route without a guard decorator gets the ``[guard]`` defaults; a decorator
option left at ``None`` gets the same default. ``unsafe_no_guard=True`` on the route turns the defaults off: an
unset ``pii`` is then ``"allow"`` on both sides and every other unset check is off (explicit decorator options still
apply; ``ctx.untrusted`` keeps its checks, since only a handler that asks for them gets them). The input size default is
the policy pack's existing input cap (``[policy] max_input_tokens``), so an unset ``max_chars`` adds no check.
"""

from __future__ import annotations

import contextlib
import importlib
import inspect
import re
import typing
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, get_args

from epigram.conventions.routing import is_route_file
from epigram.decorators import GUARD_ATTR
from epigram.diagnostics import Diagnostic
from epigram.errors import StartupError
from epigram.guard import CheckAction, GuardFn, GuardMode, GuardResult, LinkAction, PiiAction

if TYPE_CHECKING:  # pragma: no cover
    from pydantic import BaseModel

    from epigram.config import Config, GuardClassifierConfig
    from epigram.conventions.discovery import RouteSpec
    from epigram.guard.blocklist import Blocklist
    from epigram.pii import PiiKind

GUARDS_DIR = Path("app") / "guards"
GUARDABLE_KINDS = frozenset({"chat", "generate", "predict"})
STREAMING_KINDS = frozenset({"chat", "generate"})  # SSE by default: a custom output guard buffers them (F409)
PII_ACTIONS: tuple[PiiAction, ...] = get_args(PiiAction)
CHECK_ACTIONS: tuple[CheckAction, ...] = get_args(CheckAction)
LINK_ACTIONS: tuple[LinkAction, ...] = get_args(LinkAction)
MODES: tuple[GuardMode, ...] = get_args(GuardMode)
MAX_RETRIES = 3
# guard.output(schema=...) is for @chat and @generate; a @predict route validates its output= model.
SCHEMA_ON_PREDICT = "guard.output schema cannot be used on @predict routes; a @predict route validates its output= model"
_ON_FAIL = re.compile(r"^(?:(block)|retry:([1-9]\d*)|fallback:(.+))$")


class GuardOptionError(ValueError):
    """Bad guard use on a route: ``code`` is ``"F406"`` (decorator misuse), ``"F410"`` (moderation the classifier
    cannot do) or ``"F212"`` (bad custom guard)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class OnFail:
    """Parsed ``on_fail``: ``"block"``, ``"retry:N"`` (``retries`` = N, 1 to 3) or ``"fallback:<model>"``."""

    action: Literal["block", "retry", "fallback"]
    retries: int = 0
    model: str | None = None


# Category to "observe" or "block", sorted; categories that are off are left out.
Moderation = tuple[tuple[str, CheckAction], ...]


@dataclass(frozen=True, slots=True)
class InputGuards:
    """Resolved input side, run in this order: ``hidden_text``, ``max_chars``, ``blocklist``, PII, ``injection``,
    ``custom`` (top decorator first), and after the cache lookup ``moderation``."""

    pii: PiiAction
    detectors: tuple[PiiKind, ...]  # kinds scanned when pii != "allow"
    max_chars: int | None  # None: only the policy pack's input cap applies
    blocklist: Blocklist | None
    custom: tuple[GuardFn, ...]
    mode: GuardMode = "enforce"
    hidden_text: bool = False  # remove hidden characters
    injection: CheckAction = "off"
    moderation: Moderation = ()


@dataclass(frozen=True, slots=True)
class OutputGuards:
    """Resolved output side, run in this order: links, images, control codes and ``leak``, then blocklist and PII, all
    on the stream; then ``schema``, ``custom`` (top decorator first) and ``moderation`` on the complete output."""

    pii: PiiAction
    detectors: tuple[PiiKind, ...]
    blocklist: Blocklist | None
    schema: type[BaseModel] | None
    on_fail: OnFail
    custom: tuple[GuardFn, ...]
    mode: GuardMode = "enforce"
    egress: bool = False  # the link, image and control code scanner runs
    images: LinkAction = "allow"
    links: LinkAction = "allow"
    link_hosts: tuple[str, ...] = ()
    leak: CheckAction = "off"
    moderation: Moderation = ()

    @property
    def buffers(self) -> bool:
        """True when the output must be complete before release: a custom output guard, or moderation that blocks."""
        return bool(self.custom) or (self.mode == "enforce" and any(a == "block" for _, a in self.moderation))


@dataclass(frozen=True, slots=True)
class RouteGuards:
    """Everything the pipeline runs for one route."""

    input: InputGuards
    output: OutputGuards
    unsafe_no_guard: bool  # the [guard] defaults are off (F801, ledger)
    decorated: bool  # the route has at least one guard decorator
    untrusted: str = "off"  # what ctx.untrusted does with a flagged item: "off", "observe", "drop", "block"
    untrusted_clean: bool = False  # ctx.untrusted removes hidden characters
    classifier: GuardClassifierConfig | None = None
    log_flagged_text: bool = False


@dataclass(frozen=True)
class GuardSpec:
    """One custom guard found in ``app/guards/``."""

    name: str  # "<module>.<function>", module relative to app/guards, dot-separated
    fn: GuardFn
    file: Path


# ------------------------------------------------------------------ validation


def check_guard_fn(fn: Any) -> str | None:
    """Why ``fn`` is not a valid custom guard (F212), or None when it is."""
    if not callable(fn):
        return f"{fn!r} is not a function"
    label = getattr(fn, "__qualname__", None) or repr(fn)
    if not inspect.iscoroutinefunction(fn):
        return f"custom guard {label} must be 'async def'"
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return f"custom guard {label} has no readable signature"
    params = list(sig.parameters.values())
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    if len(params) != 2 or any(p.kind not in positional for p in params):
        return f"custom guard {label} must take exactly two parameters (text, ctx); got ({', '.join(map(str, params))})"
    ret = sig.return_annotation
    if ret is inspect.Signature.empty:
        return None
    with contextlib.suppress(Exception):  # names imported under TYPE_CHECKING only: compare the text below
        ret = typing.get_type_hints(fn).get("return", ret)
    if ret is GuardResult or (isinstance(ret, str) and ret.strip("'\"").rsplit(".", 1)[-1] == "GuardResult"):
        return None
    return f"custom guard {label} must return GuardResult; it is annotated {ret!r}"


def parse_on_fail(value: Any) -> OnFail:
    """Parse ``on_fail``; raises `GuardOptionError` (F406)."""
    m = _ON_FAIL.match(value) if isinstance(value, str) else None
    if m is None:
        raise GuardOptionError(
            "F406", f'guard.output on_fail must be "block", "retry:N" (N 1 to {MAX_RETRIES}) or "fallback:<model>"; '
                    f"got {value!r}",
        )
    if m.group(1):
        return OnFail("block")
    if m.group(2):
        n = int(m.group(2))
        if n > MAX_RETRIES:
            raise GuardOptionError("F406", f"guard.output on_fail {value!r}: N must be from 1 to {MAX_RETRIES}")
        return OnFail("retry", retries=n)
    return OnFail("fallback", model=m.group(3))


def _pii(side: str, value: Any) -> None:
    if value is not None and value not in PII_ACTIONS:
        raise GuardOptionError("F406", f'guard.{side} pii must be "mask", "block" or "allow"; got {value!r}')


def _detectors(side: str, value: Any) -> tuple[PiiKind, ...] | None:
    if value is None:
        return None
    from epigram.pii import PiiKind

    kinds = get_args(PiiKind)
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise GuardOptionError("F406", f"guard.{side} detectors must be a list of detector names; got {value!r}")
    for k in value:
        if k not in kinds:
            raise GuardOptionError(
                "F406", f"guard.{side} detectors: unknown detector {k!r}; expected one of {', '.join(kinds)}"
            )
    return tuple(value)


def _kinds(side: str, value: Any, default: tuple[PiiKind, ...]) -> tuple[PiiKind, ...]:
    kinds = _detectors(side, value)
    return default if kinds is None else kinds


def _blocklist(side: str, value: Any, root: Path | None, max_phrases: int | None) -> Blocklist | None:
    if value is None:
        return None
    from epigram.errors import CoreError
    from epigram.guard.blocklist import MAX_PHRASES, BlocklistError, load_blocklist

    if isinstance(value, (Path, str)):
        path = Path(value)
        source: Any = path if path.is_absolute() or root is None else Path(root) / path
    elif isinstance(value, (bytes, bytearray)) or not isinstance(value, Sequence):
        raise GuardOptionError(
            "F406", f"guard.{side} blocklist must be a file path or a list of phrases; got {type(value).__name__}"
        )
    else:
        source = list(value)
    try:
        return load_blocklist(source, max_phrases=max_phrases or MAX_PHRASES)
    except (BlocklistError, CoreError) as exc:
        raise GuardOptionError("F406", f"guard.{side} blocklist: {exc}") from None


def _choice(side: str, name: str, value: Any, allowed: Sequence[str]) -> None:
    if value is not None and value not in allowed:
        raise GuardOptionError("F406", f"guard.{side} {name} must be one of {', '.join(allowed)}; got {value!r}")


def _moderation_shape(side: str, value: Any) -> None:
    if value is None or isinstance(value, str):
        _choice(side, "moderation", value, CHECK_ACTIONS)
    elif isinstance(value, Mapping):
        for cat, action in value.items():
            if not isinstance(cat, str) or not isinstance(action, str):
                raise GuardOptionError("F406", f"guard.{side} moderation must map category names to actions")
            _choice(side, f"moderation[{cat!r}]", action, CHECK_ACTIONS)
    else:
        raise GuardOptionError(
            "F406", f"guard.{side} moderation must be an action or a dict of category to action; got {value!r}"
        )


def _moderation(side: str, value: Any, config: Config, explicit: bool) -> Moderation:
    """The resolved table of one side. A category a decorator names that the format cannot detect on that side is F410;
    one from ``[guard] moderation`` (checked against both sides when the config loads) is left out of the side."""
    table = dict(value) if isinstance(value, Mapping) else {}
    wanted = {c: a for c, a in table.items() if a != "off"}
    if value == "off" or (isinstance(value, Mapping) and not wanted):
        return ()
    cc = config.guard.classifier
    if cc is None:
        raise GuardOptionError("F410", f"guard.{side} moderation needs a [guard.classifier] in epigram.toml")
    from epigram.runtime import guard_seams

    known = guard_seams.detects(cc.format, side)
    if not isinstance(value, Mapping):
        return tuple((c, value) for c in sorted(known))
    missing = sorted(set(wanted) - known)
    if missing and explicit:
        raise GuardOptionError(
            "F410", f"guard.{side} moderation: format {cc.format!r} cannot detect {', '.join(missing)} on the {side} "
                    f"side; it detects {', '.join(sorted(known))}",
        )
    return tuple(sorted((c, a) for c, a in wanted.items() if c in known))


def _link_hosts(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or not all(isinstance(h, str) for h in value):
        raise GuardOptionError("F406", f"guard.output link_hosts must be a list of host names; got {value!r}")
    from epigram.runtime import guard_seams

    try:
        return guard_seams.hosts(value)
    except ValueError as exc:
        raise GuardOptionError("F406", f"guard.output link_hosts: {exc}") from None


def _max_chars(value: Any) -> None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
        raise GuardOptionError("F406", f"guard.input max_chars must be a positive int; got {value!r}")


def _schema(value: Any) -> None:
    if value is None:
        return
    from pydantic import BaseModel

    if not (isinstance(value, type) and issubclass(value, BaseModel)):
        raise GuardOptionError("F406", f"guard.output schema must be a pydantic model class; got {value!r}")


def _raw(handler: Callable[..., Any]) -> dict[str, Any] | None:
    return getattr(handler, GUARD_ATTR, None)


def _validate(
    raw: dict[str, Any], kind: str, root: Path | None, config: Config | None
) -> tuple[Blocklist | None, Blocklist | None, OnFail]:
    if kind not in GUARDABLE_KINDS:
        what = "plain routes" if kind == "plain" else f"@{kind} routes"
        raise GuardOptionError("F406", f"guards cannot be used on {what}; they guard @chat, @generate and @predict routes")
    if raw.get("repeated"):
        raise GuardOptionError("F406", f"{raw['repeated'][0]} is applied more than once to the same route")
    max_phrases = config.guard.blocklist_max_phrases if config is not None else None
    inp, out = raw.get("input") or {}, raw.get("output") or {}
    _pii("input", inp.get("pii"))
    _detectors("input", inp.get("detectors"))
    _max_chars(inp.get("max_chars"))
    _choice("input", "injection", inp.get("injection"), CHECK_ACTIONS)
    _choice("input", "mode", inp.get("mode"), MODES)
    _moderation_shape("input", inp.get("moderation"))
    in_bl = _blocklist("input", inp.get("blocklist"), root, max_phrases)
    _pii("output", out.get("pii"))
    _detectors("output", out.get("detectors"))
    _schema(out.get("schema"))
    _choice("output", "images", out.get("images"), LINK_ACTIONS)
    _choice("output", "links", out.get("links"), LINK_ACTIONS)
    _choice("output", "leak", out.get("leak"), CHECK_ACTIONS)
    _choice("output", "mode", out.get("mode"), MODES)
    _link_hosts(out.get("link_hosts"))
    _moderation_shape("output", out.get("moderation"))
    if kind == "predict" and out.get("schema") is not None:
        raise GuardOptionError("F406", SCHEMA_ON_PREDICT)
    on_fail = parse_on_fail(out.get("on_fail", "block"))
    if on_fail.model is not None and config is not None and on_fail.model not in config.models:
        raise GuardOptionError(
            "F406", f"guard.output on_fail {out.get('on_fail')!r}: model {on_fail.model!r} is not defined in epigram.toml"
        )
    out_bl = _blocklist("output", out.get("blocklist"), root, max_phrases)
    for fn, on in raw.get("custom", []):
        if on not in ("input", "output"):
            raise GuardOptionError("F406", f'guard.custom on must be "input" or "output"; got {on!r}')
        problem = check_guard_fn(fn)
        if problem is not None:
            raise GuardOptionError("F212", problem)
    return in_bl, out_bl, on_fail


def validate_route_guards(handler: Callable[..., Any], kind: str, *, root: Path | None = None,
                          config: Config | None = None) -> None:
    """Check the guard decorators of one handler (discovery calls it without a config). Loads named blocklist files
    (relative to ``root``) so a missing file fails at startup. Raises `GuardOptionError`."""
    raw = _raw(handler)
    if raw is not None:
        _validate(raw, kind, root, config)


def _chain(config: Config, name: str | None) -> list[str]:
    """``name`` and its fallbacks, transitively (as `epigram.models.registry.ModelRegistry` builds a chain)."""
    order: list[str] = []
    todo = [name] if name else []
    while todo:
        n = todo.pop(0)
        if n in order or n not in config.models:
            continue
        order.append(n)
        todo.extend(config.models[n].fallback)
    return order


def _check_local_schema(schema: Any, model: str | None, on_fail: OnFail, config: Config) -> None:
    """F407 at startup: a schema route whose model chain (or ``on_fail`` fallback chain) has a local model must
    compile to a grammar; an unsupported JSON Schema feature is never silently ignored."""
    if schema is None:
        return
    names = _chain(config, model) + _chain(config, on_fail.model)
    if not any(config.models[n].provider == "local" for n in names):
        return
    from epigram.guard.grammar import UnsupportedSchema, compile_schema
    from epigram.guard.schema import json_schema

    try:
        compile_schema(json_schema(schema))
    except UnsupportedSchema as exc:
        raise GuardOptionError(
            "F407", f"guard.output schema {schema.__name__} cannot be used with a local model: {exc.pointer}: {exc.reason}"
        ) from None


def route_guards(spec: RouteSpec, config: Config, root: Path | None = None) -> RouteGuards | None:
    """The resolved guards of a route, defaults from ``config.guard`` merged in; None for route kinds that are not
    guarded (plain, ``@embed``). Raises `GuardOptionError` (F406, F410, F212) for bad decorator use."""
    raw = _raw(spec.handler)
    if spec.kind not in GUARDABLE_KINDS:
        if raw is not None:
            _validate(raw, spec.kind, root, config)  # raises F406
        return None
    in_bl, out_bl, on_fail = _validate(raw, spec.kind, root, config) if raw is not None else (None, None, OnFail("block"))
    unsafe = bool(spec.options.get("unsafe_no_guard"))
    g = config.guard
    inp = (raw or {}).get("input") or {}
    out = (raw or {}).get("output") or {}
    custom = (raw or {}).get("custom", [])
    in_default_kinds = tuple(g.input_detectors) or tuple(config.pii.detectors)
    _check_local_schema(out.get("schema"), spec.options.get("model"), on_fail, config)

    def pick(options: Mapping[str, Any], name: str, off: str) -> Any:
        """The decorator's value, else the [guard] default, else `off` when the route has no default guards."""
        value = options.get(name)
        return value if value is not None else off if unsafe else getattr(g, name)

    def moderation(side: str, options: Mapping[str, Any]) -> Moderation:
        return _moderation(side, pick(options, "moderation", "off"), config, options.get("moderation") is not None)

    images, links, leak = pick(out, "images", "allow"), pick(out, "links", "allow"), out.get("leak") or "off"
    hosts = _link_hosts(out.get("link_hosts"))
    return RouteGuards(
        input=InputGuards(
            pii=inp.get("pii") or ("allow" if unsafe else g.input_pii),
            detectors=_kinds("input", inp.get("detectors"), in_default_kinds),
            max_chars=inp.get("max_chars"),
            blocklist=in_bl,
            custom=tuple(fn for fn, on in custom if on == "input"),
            mode=inp.get("mode") or g.mode,
            hidden_text=g.hidden_text == "strip" and not unsafe,
            injection=pick(inp, "injection", "off"),
            moderation=moderation("input", inp),
        ),
        output=OutputGuards(
            pii=out.get("pii") or ("allow" if unsafe else g.output_pii),
            detectors=_kinds("output", out.get("detectors"), tuple(g.output_detectors)),
            blocklist=out_bl,
            schema=out.get("schema"),
            on_fail=on_fail,
            custom=tuple(fn for fn, on in custom if on == "output"),
            mode=out.get("mode") or g.mode,
            egress=not unsafe or images != "allow" or links != "allow" or leak != "off",
            images=images,
            links=links,
            link_hosts=hosts if hosts is not None else _link_hosts(g.link_hosts) or (),
            leak=leak,
            moderation=moderation("output", out),
        ),
        unsafe_no_guard=unsafe,
        decorated=raw is not None,
        untrusted=g.untrusted,
        untrusted_clean=g.hidden_text == "strip",
        classifier=g.classifier,
        log_flagged_text=g.log_flagged_text,
    )


def _rel(file: Path, root: Path | None) -> str:
    if root is None:
        return str(file)
    try:
        return Path(file).resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return str(file)


def _line(handler: Callable[..., Any]) -> int | None:
    code = getattr(inspect.unwrap(handler), "__code__", None)
    return getattr(code, "co_firstlineno", None)


def guard_warnings(specs: Sequence[RouteSpec], root: Path | None = None,
                   config: Config | None = None) -> list[Diagnostic]:
    """F409: a ``guard.custom(fn, on="output")``, or (with a ``config``) output moderation that blocks, on a ``@chat``
    or ``@generate`` route: they stream by default, and these checks need the complete output, so the stream is
    buffered. F808: ``mode="observe"`` on a decorator in a profile other than ``dev``."""
    out: list[Diagnostic] = []
    for spec in specs:
        raw = _raw(spec.handler)
        where = {"file": _rel(spec.file, root), "line": _line(spec.handler)}
        route = f"route {spec.method.upper()} {spec.path}"
        for side in ("input", "output") if raw is not None and config is not None and config.profile != "dev" else ():
            if (raw.get(side) or {}).get("mode") == "observe":
                out.append(Diagnostic.of(
                    "F808", f"{route}: guard.{side} is in observe mode in the {config.profile} profile: it records "  # type: ignore[union-attr]
                            "what it would block and lets it through",
                    hint="remove mode=\"observe\" once the false positives are handled", **where,  # type: ignore[arg-type]
                ))
        if spec.kind not in STREAMING_KINDS:
            continue
        names = [getattr(fn, "__qualname__", repr(fn)) for fn, on in (raw or {}).get("custom", []) if on == "output"]
        if names:
            out.append(Diagnostic.of(
                "F409",
                f"{route}: custom output guard {', '.join(names)} needs the complete "
                "output, so a streaming request waits for the whole answer before the first byte",
                hint="accept the buffering, or use a built-in output guard (pii, blocklist), which streams",
                **where,  # type: ignore[arg-type]
            ))
        elif config is not None:
            try:
                guards = route_guards(spec, config, root)
            except GuardOptionError:  # reported on its own
                continue
            if guards is not None and guards.output.buffers:
                out.append(Diagnostic.of(
                    "F409",
                    f"{route}: output moderation that blocks needs the complete output, so a streaming request waits "
                    "for the whole answer and its check before the first byte",
                    hint='accept the wait, or use "observe", which adds none',
                    **where,  # type: ignore[arg-type]
                ))
    return out


# ------------------------------------------------------------------ app/guards/ discovery


def guard_files(root: Path) -> list[Path]:
    guards_dir = Path(root) / GUARDS_DIR
    if not guards_dir.is_dir():
        return []
    real = guards_dir.resolve()
    return sorted(
        f for f in guards_dir.rglob("*.py")
        if is_route_file(f.relative_to(guards_dir)) and f.resolve().is_relative_to(real)
    )


def _f212(message: str, file: Path, root: Path, line: int | None = None) -> StartupError:
    return StartupError(message, diagnostic=Diagnostic.of("F212", message, file=_rel(file, root), line=line))


def discover_guards(root: Path) -> list[GuardSpec]:
    """Import every file in ``app/guards/`` and check each public function in it (F212). Run by
    ``epigram.conventions.discovery.discover`` after the project root is on ``sys.path``."""
    root = Path(root).resolve()
    out: list[GuardSpec] = []
    for file in guard_files(root):
        rel = file.relative_to(root).with_suffix("")
        if not all(part.isidentifier() for part in rel.parts):
            raise _f212(f"{file}: cannot import a guard file whose path is not made of Python identifiers", file, root)
        modname = ".".join(rel.parts)
        try:
            module = importlib.import_module(modname)
        except (Exception, SystemExit) as exc:
            line = getattr(exc, "lineno", None) if isinstance(exc, SyntaxError) else None
            raise _f212(f"{file}: import failed: {type(exc).__name__}: {exc}", file, root, line) from exc
        prefix = ".".join(rel.relative_to(GUARDS_DIR).parts)
        for name, fn in inspect.getmembers(module, inspect.isfunction):
            if name.startswith("_") or fn.__module__ != module.__name__:
                continue
            problem = check_guard_fn(fn)
            if problem is not None:
                raise _f212(f"{file}: {problem}", file, root, _line(fn))
            out.append(GuardSpec(name=f"{prefix}.{name}", fn=fn, file=file))
    return out
