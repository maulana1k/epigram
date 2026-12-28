"""Secure-by-default policy pack (decision A8).

Every route gets auth, rate limits, budgets, body size limits, input caps and a request timeout:

- AI routes: auth, body size, input caps, output cap, request and token buckets, budget check, timeout.
- Plain routes: auth, body size (when the handler takes a body), the request bucket of the caller's limits profile
  (``requests_per_min``), timeout.
- Every ``ctx.models[name]`` call, on any route: input caps, output cap, token bucket, budget check, cost recorded.
- A ``system`` message anywhere in a request body or job payload is refused (decision R6).
- The timeout counts from the request start and covers auth and the body read.

``unsafe_public`` routes use one shared identity, ``public:<METHOD> <path>`` on the ``default`` profile, for all of the
above. A route opts out of a part only with an explicit ``unsafe_*`` option (it then applies to every check of that
kind on the route, ``ctx.models`` calls included): a keyword on ``@chat``, ``@generate`` and ``@embed``, or the
``@epigram.policy(...)`` decorator on a plain handler. Each opt-out is logged as a warning at startup, reported as F801
by ``epigram check`` and listed by the risk ledger through :func:`opt_outs`.
"""

from __future__ import annotations

import inspect
import logging
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from epigram.config import PolicyConfig
    from epigram.conventions.discovery import RouteSpec

log = logging.getLogger("epigram.policy")

# Attribute set by ``@epigram.policy(...)`` on a handler: {"unsafe_public": True, ...} (only the options set to True).
POLICY_ATTR = "__epigram_policy__"

# Every opt-out and the part of the policy pack it turns off (the risk ledger's "bypasses").
UNSAFE_OPTIONS: dict[str, str] = {
    "unsafe_public": "auth",
    "unsafe_no_limits": "limits",
    "unsafe_no_budget": "budget",
    "unsafe_no_timeout": "timeout",
    "unsafe_no_guard": "default guards",  # @chat, @generate and @predict only
    "unsafe_client_system": "client role check",  # @chat; other routes with @policy
}


@dataclass(frozen=True, slots=True)
class RoutePolicy:
    """The opt-outs of one route. All False is the default: the full pack applies."""

    unsafe_public: bool = False
    unsafe_no_limits: bool = False
    unsafe_no_budget: bool = False
    unsafe_no_timeout: bool = False
    unsafe_no_guard: bool = False
    unsafe_client_system: bool = False

    @property
    def options(self) -> list[str]:
        """The `unsafe_*` options set on the route, in declaration order of UNSAFE_OPTIONS."""
        return [name for name in UNSAFE_OPTIONS if getattr(self, name)]


@dataclass(frozen=True, slots=True)
class OptOut:
    """One `unsafe_*` option on one route: the record the startup warning, F801 and the risk ledger use."""

    file: Path
    line: int | None  # 1-based first line of the handler (its first decorator), None when unknown
    method: str  # lower-case handler name: "post", "get", ...
    path: str  # route path, e.g. "/chat"
    option: str  # e.g. "unsafe_public"

    @property
    def bypasses(self) -> str:
        return UNSAFE_OPTIONS[self.option]

    @property
    def route(self) -> str:
        return f"{self.method.upper()} {self.path}"


def policy_options(**opts: bool) -> dict[str, bool]:
    """Validated `unsafe_*` keyword values for a decorator (only the ones set to True are kept)."""
    out: dict[str, bool] = {}
    for name, value in opts.items():
        if name not in UNSAFE_OPTIONS:
            raise TypeError(f"unknown policy option {name!r}")
        if not isinstance(value, bool):
            raise TypeError(f"{name} must be True or False, got {type(value).__name__}")
        if value:
            out[name] = True
    return out


def route_policy(spec: RouteSpec) -> RoutePolicy:
    """The policy of a route: `unsafe_*` options from the AI decorator and from ``@epigram.policy`` (either one
    setting an option to True opts the route out)."""
    flags = {name: bool(spec.options.get(name)) for name in UNSAFE_OPTIONS}
    extra = getattr(spec.handler, POLICY_ATTR, None) or {}
    for name in UNSAFE_OPTIONS:
        flags[name] = flags[name] or bool(extra.get(name))
    return RoutePolicy(**flags)


def _line(handler: Callable[..., Any]) -> int | None:
    """First line of the handler (its first decorator, where the `unsafe_*` option is written)."""
    code = getattr(inspect.unwrap(handler), "__code__", None)
    return getattr(code, "co_firstlineno", None)


def opt_outs(specs: Iterable[RouteSpec]) -> list[OptOut]:
    """Every `unsafe_*` opt-out over the given routes, one record per (route, option). Internal registry for the
    startup warning, `epigram check` (F801) and the risk ledger."""
    out: list[OptOut] = []
    for spec in specs:
        pol = route_policy(spec)
        for option in pol.options:
            out.append(OptOut(Path(spec.file), _line(spec.handler), spec.method, spec.path, option))
    return out


def _rel(file: Path, root: Path | None) -> str:
    if root is None:
        return str(file)
    try:
        return Path(file).resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return str(file)


def warn_opt_outs(specs: Iterable[RouteSpec], root: Path | None = None) -> list[OptOut]:
    """Log one warning per opt-out (file, route, option) at startup. Returns the records."""
    records = opt_outs(specs)
    for r in records:
        where = _rel(r.file, root) + (f":{r.line}" if r.line else "")
        log.warning("%s: warning F801: route %s opts out of %s with %s=True", where, r.route, r.bypasses, r.option)
    return records


def deadline(config: PolicyConfig, pol: RoutePolicy, start: float) -> float:
    """Absolute deadline (event loop clock) for a request that started at `start`; +inf with unsafe_no_timeout."""
    if pol.unsafe_no_timeout:
        return math.inf
    return start + config.request_timeout_s
