"""Guard decorators and `GuardResult` (decision R4).

Stack under the route decorator of a `@chat`, `@generate` or `@predict` route, in either order, like `@cache`:

    @chat(model="fast")
    @guard.input(pii="mask", blocklist="rules/banned.txt", max_chars=8000)
    @guard.output(pii="mask")
    @guard.custom(no_competitors)
    async def post(req: Chat, ctx: Context) -> stream[str]: ...

The decorators only attach metadata (``epigram.decorators.GUARD_ATTR``); the function is returned unchanged. Options are
validated when the route is discovered: misuse is F406, a bad custom guard function F212
(``epigram.conventions.guards``). ``None`` for an option means "use the ``[guard]`` default".

Order on input: hidden characters, ``max_chars``, blocklist, PII, injection rules, custom guards in decorator order (top
first), then, after the cache lookup, the classifier (``moderation``). Order on output: links, images and control
codes, ``leak``, blocklist, PII, ``schema``, custom guards, ``moderation``. ``guard.custom(fn, on="output")`` and an output
``moderation`` that blocks need the complete output, so they buffer a streaming route (F409).

``mode="observe"`` on a side records what would have been blocked and blocks nothing. Masking and stripping still
happen, and a check set to block that can mask or strip does that instead.

A route file imports this module, so it stays light (decision A16): no config, pydantic or C++ extension imports.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from epigram.decorators import GUARD_ATTR

if TYPE_CHECKING:  # pragma: no cover  (annotations only)
    from pydantic import BaseModel

    from epigram.context import Context
    from epigram.pii import PiiKind

__all__ = ["CheckAction", "GuardFn", "GuardMode", "GuardResult", "LinkAction", "PiiAction", "guard"]

PiiAction = Literal["mask", "block", "allow"]
GuardMode = Literal["enforce", "observe"]
CheckAction = Literal["off", "observe", "block"]
LinkAction = Literal["allow", "observe", "strip", "block"]

F = TypeVar("F", bound=Callable[..., Any])


@dataclass(frozen=True, slots=True)
class GuardResult:
    """What a custom guard returns: pass, block (with a reason) or replace the checked text."""

    allowed: bool
    reason: str | None = None  # logged after redaction; never sent to the client
    replacement: str | None = None  # text that replaces the checked text when allowed

    @classmethod
    def ok(cls) -> GuardResult:
        """The text passes unchanged."""
        return cls(True)

    @classmethod
    def block(cls, reason: str) -> GuardResult:
        """The text is blocked (422 `guard_blocked`). `reason` is logged after redaction, never sent to the client."""
        return cls(False, reason=reason)

    @classmethod
    def replace(cls, text: str) -> GuardResult:
        """The text passes, replaced by `text`."""
        return cls(True, replacement=text)


GuardFn = Callable[[str, "Context"], Awaitable[GuardResult]]


def _meta(fn: Any) -> dict[str, Any]:
    meta = getattr(fn, GUARD_ATTR, None)
    if meta is None:
        meta = {"input": None, "output": None, "custom": [], "repeated": []}
        setattr(fn, GUARD_ATTR, meta)
    return meta


def _side(name: str, options: dict[str, Any]) -> Callable[[F], F]:
    def deco(fn: F) -> F:
        meta = _meta(fn)
        if meta[name] is not None:
            meta["repeated"].append(f"guard.{name}")  # reported as F406 at discovery
        else:
            meta[name] = options
        return fn

    return deco


class guard:  # a namespace: guard.input, guard.output, guard.custom
    """Guard decorators for `@chat`, `@generate` and `@predict` routes: `guard.input`, `guard.output`, `guard.custom`."""

    def __new__(cls, *args: Any, **kwargs: Any) -> guard:  # noqa: PYI034  (always raises)
        raise TypeError("guard is a namespace: use @guard.input(...), @guard.output(...) or @guard.custom(fn)")

    @staticmethod
    def input(
        *,
        pii: PiiAction | None = None,
        blocklist: str | Sequence[str] | None = None,
        max_chars: int | None = None,
        detectors: Sequence[PiiKind] | None = None,
        injection: CheckAction | None = None,
        moderation: CheckAction | Mapping[str, CheckAction] | None = None,
        mode: GuardMode | None = None,
    ) -> Callable[[F], F]:
        """Check the request text before the cache lookup, the budget check and the model call. `moderation` (one
        action, or one per category) needs `[guard.classifier]` and runs after the cache lookup."""
        return _side("input", {"pii": pii, "blocklist": blocklist, "max_chars": max_chars, "detectors": detectors,
                               "injection": injection, "moderation": moderation, "mode": mode})

    @staticmethod
    def output(
        *,
        schema: type[BaseModel] | None = None,
        blocklist: str | Sequence[str] | None = None,
        pii: PiiAction | None = None,
        detectors: Sequence[PiiKind] | None = None,
        on_fail: str = "block",
        images: LinkAction | None = None,
        links: LinkAction | None = None,
        link_hosts: Sequence[str] | None = None,
        leak: CheckAction | None = None,
        moderation: CheckAction | Mapping[str, CheckAction] | None = None,
        mode: GuardMode | None = None,
    ) -> Callable[[F], F]:
        """Check the model output as it streams, before it reaches the client and the cache. `images` and `links`
        apply to hosts that are not in `link_hosts` (exact, or "*.example.com"); `leak` looks for the system prompt."""
        return _side(
            "output",
            {"schema": schema, "blocklist": blocklist, "pii": pii, "detectors": detectors, "on_fail": on_fail,
             "images": images, "links": links, "link_hosts": link_hosts, "leak": leak, "moderation": moderation,
             "mode": mode},
        )

    @staticmethod
    def custom(fn: GuardFn, *, on: Literal["input", "output"] = "input") -> Callable[[F], F]:
        """Run `async fn(text, ctx) -> GuardResult` after the built-in guards of the side `on`."""

        def deco(handler: F) -> F:
            # Decorators apply bottom-up; prepend so the list is in decorator order (top first).
            _meta(handler)["custom"].insert(0, (fn, on))
            return handler

        return deco
