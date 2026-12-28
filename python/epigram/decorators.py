"""Route decorators. They only attach metadata; the function is returned unchanged.

A route file imports this module, so it stays light (decision A16): no config, storage, models, pydantic or server
imports here.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

from epigram.runtime.policy import POLICY_ATTR, policy_options

if TYPE_CHECKING:  # pragma: no cover  (annotations only: route files must not pay for pydantic here)
    from pydantic import BaseModel

    from epigram.types import File

log = logging.getLogger("epigram.decorators")

# Contract with discovery (epigram.conventions.discovery re-exports it): @chat/@generate/@embed/@predict set this attribute
# on the function to {"kind": "chat" | "generate" | "embed" | "predict", "options": {...decorator arguments...}}.
AI_ATTR = "__epigram_ai__"
# Contract with discovery and the pipeline: @cache sets {"exact": ..., "ttl": ..., "per_tenant": ...} here.
CACHE_ATTR = "__epigram_cache__"
# Contract with discovery and the pipeline: guard.input/output/custom (epigram.guard) set
# {"input": {...} | None, "output": {...} | None, "custom": [(fn, on), ...], "repeated": [...]} here. Options are stored
# as given and validated at discovery (F406, F212), like @cache.
GUARD_ATTR = "__epigram_guard__"

F = TypeVar("F", bound=Callable[..., Any])


def _attach(kind: str, options: dict[str, Any], unsafe: dict[str, bool]) -> Callable[[F], F]:
    options = {**options, **policy_options(**unsafe)}

    def deco(fn: F) -> F:
        setattr(fn, AI_ATTR, {"kind": kind, "options": options})
        return fn

    return deco


def chat(
    *,
    model: str,
    prompt: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    unsafe_public: bool = False,
    unsafe_no_limits: bool = False,
    unsafe_no_budget: bool = False,
    unsafe_no_timeout: bool = False,
    unsafe_no_guard: bool = False,
    unsafe_client_system: bool = False,
) -> Callable[[F], F]:
    """Chat route. A `system` message in the request body is refused with 422 unless `unsafe_client_system=True`."""
    return _attach(
        "chat",
        {"model": model, "prompt": prompt, "max_tokens": max_tokens, "temperature": temperature},
        {
            "unsafe_public": unsafe_public,
            "unsafe_no_limits": unsafe_no_limits,
            "unsafe_no_budget": unsafe_no_budget,
            "unsafe_no_timeout": unsafe_no_timeout,
            "unsafe_no_guard": unsafe_no_guard,
            "unsafe_client_system": unsafe_client_system,
        },
    )


def generate(
    *,
    model: str,
    prompt: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    unsafe_public: bool = False,
    unsafe_no_limits: bool = False,
    unsafe_no_budget: bool = False,
    unsafe_no_timeout: bool = False,
    unsafe_no_guard: bool = False,
) -> Callable[[F], F]:
    return _attach(
        "generate",
        {"model": model, "prompt": prompt, "max_tokens": max_tokens, "temperature": temperature},
        {
            "unsafe_public": unsafe_public,
            "unsafe_no_limits": unsafe_no_limits,
            "unsafe_no_budget": unsafe_no_budget,
            "unsafe_no_timeout": unsafe_no_timeout,
            "unsafe_no_guard": unsafe_no_guard,
        },
    )


def embed(
    *,
    model: str,
    unsafe_public: bool = False,
    unsafe_no_limits: bool = False,
    unsafe_no_budget: bool = False,
    unsafe_no_timeout: bool = False,
) -> Callable[[F], F]:
    return _attach(
        "embed",
        {"model": model},
        {
            "unsafe_public": unsafe_public,
            "unsafe_no_limits": unsafe_no_limits,
            "unsafe_no_budget": unsafe_no_budget,
            "unsafe_no_timeout": unsafe_no_timeout,
        },
    )


def predict(
    model: str,
    *,
    input: type[BaseModel] | type[File],  # noqa: PYI055  (the documented spelling)
    output: type[BaseModel],
    max_body_bytes: int | None = None,
    unsafe_public: bool = False,
    unsafe_no_limits: bool = False,
    unsafe_no_budget: bool = False,
    unsafe_no_timeout: bool = False,
    unsafe_no_guard: bool = False,
) -> Callable[[F], F]:
    """Typed task route over any model: `input` is a pydantic model or `epigram.File` (a raw media
    body or a base64 JSON object), `output` a pydantic model. The handler's body annotation must equal `input` (F207).
    `max_body_bytes` raises the request body limit for this route. The response is
    `{"output", "usage", "cost_usd", "request_id"}`."""
    if max_body_bytes is not None and (isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int)
                                       or max_body_bytes < 1):
        raise ValueError("@predict max_body_bytes must be a positive int")
    return _attach(
        "predict",
        {"model": model, "input": input, "output": output, "max_body_bytes": max_body_bytes},
        {
            "unsafe_public": unsafe_public,
            "unsafe_no_limits": unsafe_no_limits,
            "unsafe_no_budget": unsafe_no_budget,
            "unsafe_no_timeout": unsafe_no_timeout,
            "unsafe_no_guard": unsafe_no_guard,
        },
    )


def cache(*, exact: bool = True, ttl: str | None = None, per_tenant: bool = True) -> Callable[[F], F]:
    """Exact response cache on a `@chat`, `@generate` or `@predict` route; stacks with the
    route decorator in either order. A hit replays the stored answer without calling the model. `ttl` such as `"1h"`
    (default `[cache] default_ttl`); `per_tenant=False` shares entries across tenants (F804). Other route kinds and
    invalid values are F405 at startup."""

    def deco(fn: F) -> F:
        if getattr(fn, CACHE_ATTR, None) is not None:
            raise ValueError("@cache is applied twice to the same route")
        setattr(fn, CACHE_ATTR, {"exact": exact, "ttl": ttl, "per_tenant": per_tenant})
        return fn

    return deco


def policy(
    *,
    unsafe_public: bool = False,
    unsafe_no_limits: bool = False,
    unsafe_no_budget: bool = False,
    unsafe_no_timeout: bool = False,
    unsafe_client_system: bool = False,
) -> Callable[[F], F]:
    """Opt a plain handler out of parts of the secure-by-default policy pack. Each opt-out is recorded."""
    options = policy_options(
        unsafe_public=unsafe_public,
        unsafe_no_limits=unsafe_no_limits,
        unsafe_no_budget=unsafe_no_budget,
        unsafe_no_timeout=unsafe_no_timeout,
        unsafe_client_system=unsafe_client_system,
    )

    def deco(fn: F) -> F:
        merged = {**(getattr(fn, POLICY_ATTR, None) or {}), **options}
        setattr(fn, POLICY_ATTR, merged)
        return fn

    return deco
