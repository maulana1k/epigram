"""Per-request Context and BoundModel."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from epigram.conventions import di
from epigram.observe.trace import Trace

# A route file imports Context for its annotation, so this module stays light (decision A16): config, models, storage
# and types are needed only for annotations, which stay strings at runtime.
if TYPE_CHECKING:  # pragma: no cover
    from epigram.config import Config
    from epigram.conventions.prompts import PromptRegistry
    from epigram.models.registry import ResolvedModel
    from epigram.prompts import Prompt
    from epigram.runtime.request_guards import RequestGuards
    from epigram.runtime.runs import Run
    from epigram.storage.base import ApiKey, Tenant
    from epigram.types import Completion, Delta, Message

# Options that have a precedence chain; everything else is passed through untouched.
_LAYERED = ("max_tokens", "temperature")


class BoundModel:
    """Delegates to a ResolvedModel after applying option precedence:

    explicit call arguments > request body fields > decorator arguments > model config defaults.

    The last layer is applied by the model itself: options nobody set are omitted from the call.
    `None` at any layer means "not set".
    """

    def __init__(
        self,
        model: ResolvedModel,
        *,
        decorator: Mapping[str, Any] | None = None,
        request: Mapping[str, Any] | None = None,
        guards: RequestGuards | None = None,
    ):
        self.model = model
        self._guards = guards
        self._run: Callable[..., Run] | None = None  # set by the pipeline on routes that can start agent runs
        self._decorator = dict(decorator or {})
        self._request = dict(request or {})

    def _opts(self, explicit: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in explicit.items() if v is not None}
        for key in _LAYERED:
            if key in out:
                continue
            for layer in (self._request, self._decorator):
                if layer.get(key) is not None:
                    out[key] = layer[key]
                    break
        return out

    def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:
        opts = self._opts(opts)
        if self._guards is not None and self._guards.active:
            messages, opts = self._guards.outgoing(messages, opts)
            if self._guards.keeps_call:
                return self._noted(self._guards, messages, opts)
        return self.model.stream(messages, **opts)

    async def _noted(self, guards: RequestGuards, messages: list[Message], opts: dict[str, Any]) -> AsyncIterator[Delta]:
        """`stream` on a schema route: tells the guards when the call starts, which is when it is first read."""
        guards.sent(messages, opts)
        async with contextlib.aclosing(self.model.stream(messages, **opts)) as inner:
            async for d in inner:
                yield d

    async def complete(self, messages: list[Message], **opts: Any) -> Completion:
        opts = self._opts(opts)
        if self._guards is not None and self._guards.active:
            messages, opts = self._guards.outgoing(messages, opts)
            self._guards.sent(messages, opts)
        return await self.model.complete(messages, **opts)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return await self.model.embed(texts)

    def run(
        self, messages: list[Message], *, tools: Sequence[str], max_steps: int = 8, max_cost_usd: float | None = None,
        **opts: Any,
    ) -> Run:
        """Let the model use tools until it answers. Return the result from the handler: it streams like `stream`.

        `tools` names the tools of `app/tools/` that this run may use, and no others. The run stops after `max_steps`
        model calls, or before the first step that starts at or above `max_cost_usd`. A tool that changes data does not
        run until a person approves the call: the response then says `waiting_approval`, and the answer is at
        `GET /runs/{id}`."""
        if self._run is None:
            raise RuntimeError("ctx.model.run works in @chat and @generate routes only")
        return self._run(self, messages, tools, max_steps, max_cost_usd, opts)


class Context:
    """What a handler gets when it declares a `ctx: Context` parameter."""

    def __init__(
        self,
        request_id: str,
        key: ApiKey | None,
        tenant: Tenant | None,
        config: Config,
        models: Mapping[str, ResolvedModel],
        model: BoundModel | None = None,
        trace: Trace | None = None,
        prompts: PromptRegistry | None = None,
        guards: RequestGuards | None = None,
    ):
        self._guards = guards
        self.request_id = request_id
        self.key = key  # None only for public plain routes (built-ins)
        self.tenant = tenant
        self.config = config
        self.models = models
        self.model = model
        self._trace = trace
        self._prompts = prompts
        self._cancelled = False

    @property
    def trace(self) -> Trace:
        """This request's trace; add custom spans with `ctx.trace.span(name, **attrs)`.

        A Context built outside the pipeline gets a detached trace that is never stored."""
        if self._trace is None:
            self._trace = Trace()
        return self._trace

    def prompt(self, name: str | None = None, version: str | None = None) -> Prompt:
        """A prompt version from `prompts/`.

        With no name: the route's `prompt=` version. With a name: that `version` (such as `"v3"`), or the highest
        version when `version` is None.

        The prompt is not sent anywhere by itself: render it and put the text where the handler wants it. Raises
        `LookupError` for an unknown name or version, or when the route sets no `prompt=` and no name is given."""
        from epigram.conventions.prompts import PromptNotFound, PromptRegistry

        prompts = self._prompts if self._prompts is not None else PromptRegistry()
        if name is None:
            if version is not None:
                raise PromptNotFound("ctx.prompt(version=...) needs a prompt name")
            options = getattr(self.model, "_decorator", None) or {}
            ref = options.get("prompt")
            if ref is None:
                raise PromptNotFound("this route sets no prompt=; call ctx.prompt(name) with a prompt name")
            return prompts.resolve(ref)
        return prompts.get(name, version)

    async def untrusted(
        self, texts: str | Sequence[str], *, source: str, mark: Literal["delimit", "words"] = "delimit"
    ) -> Message:
        """Text you did not write (search results, web pages, files, mail) as one user message that marks it as data.

        Hidden characters are removed, each item goes into a labelled block, the injection rules (and the classifier,
        when one is set) look at each item, and every later model call of this request gets one sentence in its system
        prompt that says these blocks are data. `[guard] untrusted` says what happens to a flagged item. `source` is a
        short name for the logs, written in the code. `mark="words"` also marks every word break.

        Put the message before the user's messages. This lowers the rate of simple attacks; it is not a boundary."""
        guards = self._guards
        if guards is None:
            from epigram.runtime.request_guards import RequestGuards

            guards = self._guards = RequestGuards(None, None, inline=True)
            if self.model is not None and getattr(self.model, "_guards", self) is None:
                self.model._guards = guards  # its calls get the sentence about marked text too
        return await guards.untrusted(self, texts, source=source, mark=mark)

    @property
    def feedback_url(self) -> str:
        """The path a client posts feedback on this answer to: `/feedback/<request_id>`."""
        return f"/feedback/{self.request_id}"

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def mark_cancelled(self) -> None:
        """Called by the pipeline when the client disconnects."""
        self._cancelled = True


di.CONTEXT_TYPES.add(Context)
