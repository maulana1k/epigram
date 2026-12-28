"""Model base, registry, mock."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from epigram.config import Config, ModelConfig
from epigram.errors import StartupError, UpstreamError
from epigram.models.base import collect, cost_usd
from epigram.models.mock import MockModel
from epigram.models.registry import ModelRegistry
from epigram.types import Delta, Message, Usage

MSGS = [Message(role="user", content="hi")]


def cfg(**kw) -> ModelConfig:
    base = {"provider": "mock", "price_in_per_mtok": 2.0, "price_out_per_mtok": 10.0}
    base.update(kw)
    return ModelConfig(**base)


def run(coro):
    return asyncio.run(coro)


async def agen(items):
    for it in items:
        yield it


async def drain(it):
    return [d async for d in it]


def registry(models: dict[str, ModelConfig], **extra) -> ModelRegistry:
    config = Config(models=models, root=Path("."), **extra)
    return ModelRegistry(config, httpx.AsyncClient())


def test_cost_usd():
    c = cfg(price_in_per_mtok=3.0, price_out_per_mtok=15.0)
    assert cost_usd(c, Usage(tokens_in=1_000_000, tokens_out=2_000_000)) == pytest.approx(33.0)
    assert cost_usd(cfg(price_in_per_mtok=0, price_out_per_mtok=0), Usage(10, 10)) == 0.0


def test_collect_builds_completion():
    c = cfg(price_in_per_mtok=1.0, price_out_per_mtok=1.0)
    deltas = [Delta(text="Hel"), Delta(text="lo"), Delta(finish_reason="length", usage=Usage(1_000_000, 1_000_000))]
    comp = run(collect(agen(deltas), "fast", c))
    assert comp.text == "Hello"
    assert comp.finish_reason == "length"
    assert comp.usage == Usage(1_000_000, 1_000_000)
    assert comp.model == "fast"
    assert comp.cost_usd == pytest.approx(2.0)


def _chain(primary: MockModel, secondary: MockModel):
    reg = registry({"a": cfg(fallback=["b"]), "b": cfg()})
    reg._models["a"] = primary
    reg._models["b"] = secondary
    return reg.get("a")


def test_fallback_before_first_token():
    primary = MockModel("a", cfg(), fail=UpstreamError("down", retryable=True))
    secondary = MockModel("b", cfg())
    rm = _chain(primary, secondary)
    out = run(drain(rm.stream(MSGS)))
    assert "".join(d.text for d in out) == "Hello from mock"
    assert rm.served_by == "b"


def test_no_fallback_after_first_token():
    script = [Delta(text="par")]
    primary = MockModel("a", cfg(), script=script, fail=UpstreamError("cut", retryable=True, before_first_token=False))
    secondary = MockModel("b", cfg())
    rm = _chain(primary, secondary)

    async def go():
        got = []
        with pytest.raises(UpstreamError):
            async for d in rm.stream(MSGS):
                got.append(d.text)
        return got

    assert run(go()) == ["par"]
    assert rm.served_by == "a"


def test_non_retryable_error_no_fallback():
    primary = MockModel("a", cfg(), fail=UpstreamError("bad key", retryable=False))
    secondary = MockModel("b", cfg())
    rm = _chain(primary, secondary)
    with pytest.raises(UpstreamError, match="bad key"):
        run(drain(rm.stream(MSGS)))
    assert rm.served_by is None


def test_unknown_opt_raises():
    m = MockModel("a", cfg())
    with pytest.raises(TypeError):
        run(drain(m.stream(MSGS, bogus=1)))
    with pytest.raises(TypeError):
        run(m.complete(MSGS, bogus=1))
    rm = _chain(m, MockModel("b", cfg()))
    with pytest.raises(TypeError):
        run(drain(rm.stream(MSGS, bogus=1)))


def test_served_by_set():
    rm = _chain(MockModel("a", cfg()), MockModel("b", cfg()))
    assert rm.served_by is None
    comp = run(rm.complete(MSGS))
    assert rm.served_by == "a"
    assert comp.model == "a"
    assert comp.text == "Hello from mock"
    assert comp.usage.tokens_out == 3 and not comp.usage.estimated


def test_registry_builds_providers_and_local_model():
    from epigram.models.local import LocalModel

    reg = registry({"m": cfg(), "loc": cfg(provider="local", path=Path("x.gguf"))})
    assert isinstance(reg._models["m"], MockModel)
    loc = reg._models["loc"]
    assert isinstance(loc, LocalModel) and loc.config.path == Path(".") / "x.gguf"  # resolved against the root
    rm = reg.get("loc")  # building must not raise
    # Not loaded yet: a retryable upstream error, so a fallback chain moves on.
    with pytest.raises(UpstreamError, match="not loaded") as exc:
        run(drain(rm.stream(MSGS)))
    assert exc.value.retryable
    with pytest.raises(StartupError):
        reg.get("nope")
    run(reg.startup())  # a failed load does not raise; status reports it
    st = reg.status()
    assert st["m"] == {"loaded": True, "error": None}
    assert st["loc"]["loaded"] is False and "not found" in st["loc"]["error"]
    info = reg.engine_info("loc")
    assert info["loaded"] is False and info["info"] is None and info["system_info"]
    with pytest.raises(StartupError):
        reg.engine_info("m")
    assert reg.engine_samples("active") == []
    run(reg.aclose())


def test_registry_local_needs_path():
    with pytest.raises(StartupError, match="needs path"):
        registry({"loc": cfg(provider="local")})


def test_resolved_model_passes_prefix_scope():
    seen = []

    class Probe(MockModel):
        async def stream(self, messages, **opts):  # type: ignore[override]
            seen.append(opts.get("prefix_scope"))
            yield Delta(finish_reason="stop", usage=Usage(1, 1))

    reg = registry({"fast": cfg()})
    reg.override("fast", Probe("fast", cfg()))
    rm = reg.get("fast")
    rm.prefix_scope = "tenant-1"
    run(drain(rm.stream(MSGS)))
    run(drain(rm.stream(MSGS, prefix_scope="explicit")))
    run(rm.complete(MSGS))
    run(drain(reg.get("fast").stream(MSGS)))  # a new ResolvedModel has no scope
    assert seen == ["tenant-1", "explicit", "tenant-1", None]


def test_registry_override_replaces_model():
    reg = registry({"fast": cfg()})
    scripted = MockModel("fast", cfg(), script=[Delta(text="X"), Delta(finish_reason="stop", usage=Usage(1, 1))])
    reg.override("fast", scripted)
    out = run(drain(reg.get("fast").stream(MSGS)))
    assert [d.text for d in out if d.text] == ["X"]
    with pytest.raises(StartupError, match="unknown model"):
        reg.override("nope", scripted)


def test_resolved_stream_aclose_closes_inner_stream():
    closed = []

    class Probe(MockModel):
        async def stream(self, messages, **opts):  # type: ignore[override]
            try:
                yield Delta(text="a")
                yield Delta(text="b")
            finally:
                closed.append(True)

    async def go():
        reg = registry({"fast": cfg()})
        reg.override("fast", Probe("fast", cfg()))
        gen = reg.get("fast").stream(MSGS)
        first = await gen.__anext__()
        assert first.text == "a"
        await gen.aclose()
        return list(closed)

    assert run(go()) == [True]  # closed deterministically, before aclose() returned
