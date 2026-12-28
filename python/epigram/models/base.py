"""Model protocol and shared helpers, `predict` and unit pricing included."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any, Protocol

from epigram import _core
from epigram.config import ModelConfig
from epigram.models.toolcalls import ToolSpec, specs_text, text_of
from epigram.types import Completion, Delta, Message, Prediction, Usage

COMMON_OPTS = frozenset({"max_tokens", "temperature", "system", "stop"})
LOCAL_OPTS = frozenset({"top_p", "top_k", "min_p", "repeat_penalty", "seed", "prefix_scope", "grammar"})
# Set only by epigram itself per model attempt (schema routes, `epigram.guard.schema.call_opts`): the provider's
# structured-output request fragment, and the tools of an agent loop (`ResolvedModel.tools`). Adapters accept them;
# callers of a ResolvedModel (handlers) cannot pass them.
PRIVATE_OPTS = frozenset({"_format", "_tools"})


class Model(Protocol):
    name: str
    config: ModelConfig

    async def complete(self, messages: list[Message], **opts: Any) -> Completion: ...

    def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...

    def estimate_tokens(self, messages: list[Message]) -> int: ...

    async def predict(self, inputs: Any, **opts: Any) -> Prediction: ...  # LLM models: NotImplementedError (F404)

    async def aclose(self) -> None: ...


def cost_usd(cfg: ModelConfig, usage: Usage, calls: int = 1) -> float:
    """Cost of `calls` model calls with `usage`: `price_per_call` times calls, or `price_per_unit` times
    `usage.units`, else token prices per million (D16). A price that is not set counts as 0.

    Token pricing (decision R5): `usage.tokens_in` is every input token, cached ones included, for every adapter;
    `tokens_cached` (cache reads) and `tokens_cache_write` (cache writes) are parts of it. Those parts use
    `price_cache_read_per_mtok` and `price_cache_write_per_mtok`, each falling back to the input price when unset
    (never to 0); the rest of the input uses `price_in_per_mtok`."""
    if cfg.price_per_call is not None:
        return cfg.price_per_call * calls
    if cfg.price_per_unit is not None:
        return cfg.price_per_unit * usage.units
    price_in = cfg.price_in_per_mtok or 0.0
    total_in = max(usage.tokens_in, 0)
    cached = min(max(usage.tokens_cached, 0), total_in)
    written = min(max(usage.tokens_cache_write, 0), total_in - cached)
    read_price = cfg.price_cache_read_per_mtok if cfg.price_cache_read_per_mtok is not None else price_in
    write_price = cfg.price_cache_write_per_mtok if cfg.price_cache_write_per_mtok is not None else price_in
    input_usd = (total_in - cached - written) * price_in + cached * read_price + written * write_price
    return (input_usd + usage.tokens_out * (cfg.price_out_per_mtok or 0.0)) / 1_000_000


def worst_case_usd(cfg: ModelConfig, tokens_in: int, max_tokens: int) -> float:
    """The most one call can cost before it runs (decision R5): per-call price, else `tokens_in` at the highest input
    price (a cache write can cost more than plain input) plus `max_tokens` at the output price. A per-unit price
    reserves `max_units_per_call` units, as the real units are only known after the call."""
    if cfg.price_per_call is not None:
        return cfg.price_per_call
    if cfg.price_per_unit is not None:
        return cfg.price_per_unit * cfg.max_units_per_call
    price_in = max(cfg.price_in_per_mtok or 0.0, cfg.price_cache_write_per_mtok or 0.0)
    return (max(tokens_in, 0) * price_in + max(max_tokens, 0) * (cfg.price_out_per_mtok or 0.0)) / 1_000_000


async def collect(deltas: AsyncIterator[Delta], model: str, cfg: ModelConfig) -> Completion:
    parts: list[str] = []
    finish = "stop"
    usage: Usage | None = None
    try:
        async for d in deltas:
            if d.text:
                parts.append(d.text)
            if d.finish_reason is not None:
                finish = d.finish_reason
            if d.usage is not None:
                usage = d.usage
    except BaseException as exc:  # a failure or a cancellation: the provider bills what it produced so far
        exc.partial = "".join(parts), usage  # type: ignore[attr-defined]
        raise
    if usage is None:
        usage = Usage(tokens_in=0, tokens_out=0, estimated=True)
    return Completion(
        text="".join(parts),
        finish_reason=finish,  # type: ignore[arg-type]
        usage=usage,
        model=model,
        cost_usd=cost_usd(cfg, usage),
    )


def check_opts(opts: dict[str, Any], *, public: bool = False) -> None:
    """Unknown options raise TypeError. Local-only options are accepted by every model so a
    fallback chain can mix hosted and local models; hosted adapters ignore them. ``public=True`` (the options a
    handler passes) also rejects the private options in `PRIVATE_OPTS`."""
    unknown = set(opts) - COMMON_OPTS - LOCAL_OPTS
    if not public:
        unknown -= PRIVATE_OPTS
    if unknown:
        raise TypeError(f"unknown model option(s): {', '.join(sorted(unknown))}")


def build_messages(messages: list[Message], opts: dict[str, Any]) -> list[Message]:
    system = opts.get("system")
    if system:
        return [Message(role="system", content=system), *messages]
    return list(messages)


def estimate_text(text: str, cfg: ModelConfig) -> int:
    return int(_core.estimate_tokens(text, cfg.chars_per_token))


class ModelBase:
    """Shared behaviour: estimate_tokens, complete() via stream(), no-op aclose()."""

    name: str
    config: ModelConfig
    supports_tools = False  # True: `stream` takes `_tools` and ends a turn that asks for them with a ToolDelta

    def stream(self, messages: list[Message], **opts: Any) -> AsyncIterator[Delta]:
        raise NotImplementedError

    async def complete(self, messages: list[Message], **opts: Any) -> Completion:
        return await collect(self.stream(messages, **opts), self.name, self.config)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError(f"model {self.name!r} has no embeddings support")

    def estimate_tokens(self, messages: list[Message], tools: Sequence[ToolSpec] = ()) -> int:
        """`tools`: those sent with the call. Only epigram passes them, to a model with `supports_tools`."""
        texts = [text_of(m) for m in messages]
        return estimate_text("\n".join([specs_text(tools), *texts] if tools else texts), self.config)

    async def predict(self, inputs: Any, **opts: Any) -> Prediction:
        raise NotImplementedError(
            f"F404: model {self.name!r} ({self.config.provider}) is a language model and has no predict(); "
            "use @chat, @generate or @embed, or point @predict at an onnx, python or protocol = \"http\" model"
        )

    async def aclose(self) -> None:
        return None
