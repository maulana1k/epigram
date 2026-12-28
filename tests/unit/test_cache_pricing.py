"""Cached-token prices and one meaning of tokens_in across adapters (hand-written recordings, offline)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from epigram.config import ConfigError, ModelConfig, ProviderConfig, load_config
from epigram.models.anthropic import AnthropicModel
from epigram.models.base import cost_usd, worst_case_usd
from epigram.models.openai_compat import OpenAICompatModel
from epigram.runtime.costs import chain_worst_usd
from epigram.types import Message, Usage

REC = Path(__file__).resolve().parent.parent / "recordings"
MSGS = [Message(role="user", content="Hi")]


def sse(name: str) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(REC / name).read_bytes())


def _http(name: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda r: sse(name)))


def cfg(provider: str, **prices: float) -> ModelConfig:
    return ModelConfig(provider=provider, name="<model-id>", price_in_per_mtok=3.0, price_out_per_mtok=15.0, **prices)


def complete(model):
    return asyncio.run(model.complete(MSGS))


def test_anthropic_tokens_in_includes_cache_reads_and_writes():
    # anthropic_stream_cached.sse: input_tokens 20, cache_creation_input_tokens 300, cache_read_input_tokens 1200
    m = AnthropicModel("smart", cfg("anthropic"), ProviderConfig(), _http("anthropic_stream_cached.sse"))
    comp = complete(m)
    assert comp.usage == Usage(tokens_in=1520, tokens_out=15, tokens_cached=1200, tokens_cache_write=300)


def test_anthropic_cost_uses_cache_prices():
    c = cfg("anthropic", price_cache_read_per_mtok=0.3, price_cache_write_per_mtok=3.75)
    m = AnthropicModel("smart", c, ProviderConfig(), _http("anthropic_stream_cached.sse"))
    comp = complete(m)
    # 20 fresh at 3.0, 1200 read at 0.3, 300 written at 3.75, 15 out at 15.0
    assert comp.cost_usd == pytest.approx((20 * 3.0 + 1200 * 0.3 + 300 * 3.75 + 15 * 15.0) / 1e6)


def test_anthropic_cached_tokens_never_free_without_a_cache_price():
    m = AnthropicModel("smart", cfg("anthropic"), ProviderConfig(), _http("anthropic_stream_cached.sse"))
    # Unset cache prices fall back to the input price: all 1520 input tokens at 3.0 (before: 20 only).
    assert complete(m).cost_usd == pytest.approx((1520 * 3.0 + 15 * 15.0) / 1e6)


def test_openai_cached_tokens_not_charged_twice():
    # openai_stream_ok.sse: prompt_tokens 12 (cached_tokens 4 included), completion_tokens 3
    c = cfg("openai", price_cache_read_per_mtok=1.5)
    m = OpenAICompatModel("fast", c, ProviderConfig(base_url="https://example.test/v1"), _http("openai_stream_ok.sse"))
    comp = complete(m)
    assert comp.usage == Usage(tokens_in=12, tokens_out=3, tokens_cached=4)
    assert comp.cost_usd == pytest.approx((8 * 3.0 + 4 * 1.5 + 3 * 15.0) / 1e6)


def test_cost_usd_parts_clamped_to_tokens_in():
    c = cfg("openai", price_cache_read_per_mtok=1.0, price_cache_write_per_mtok=2.0)
    # inconsistent counts never price more input tokens than tokens_in
    u = Usage(tokens_in=10, tokens_out=0, tokens_cached=8, tokens_cache_write=5)
    assert cost_usd(c, u) == pytest.approx((8 * 1.0 + 2 * 2.0) / 1e6)
    assert cost_usd(c, Usage(tokens_in=10, tokens_out=0)) == pytest.approx(10 * 3.0 / 1e6)


def test_worst_case_uses_highest_input_price_and_output_cap():
    c = cfg("openai", price_cache_write_per_mtok=3.75)
    assert worst_case_usd(c, 1000, 200) == pytest.approx((1000 * 3.75 + 200 * 15.0) / 1e6)
    assert worst_case_usd(ModelConfig(provider="onnx", price_per_call=0.01), 999, 999) == 0.01
    # per unit: the units are known only after the call, so max_units_per_call units are reserved (default 1)
    assert worst_case_usd(ModelConfig(provider="onnx", price_per_unit=0.5, unit="image"), 9, 9) == 0.5
    assert worst_case_usd(ModelConfig(provider="onnx", price_per_unit=0.5, unit="page", max_units_per_call=20), 9, 9) == 10.0
    cheap, dear = cfg("openai"), ModelConfig(provider="openai", name="<b>", price_in_per_mtok=10.0,
                                             price_out_per_mtok=30.0, max_tokens=50)
    # the chain reserves its priciest model; None: each model's own max_tokens under the cap
    assert chain_worst_usd([cheap, dear], 100, 10, 4096) == pytest.approx((100 * 10.0 + 10 * 30.0) / 1e6)
    assert chain_worst_usd([cheap], 0, None, 100) == pytest.approx(100 * 15.0 / 1e6)


LLM = '[models.m]\nprovider = "mock"\nprice_in_per_mtok = 1\nprice_out_per_mtok = 2\n'


def write(tmp_path: Path, body: str) -> Path:
    (tmp_path / "epigram.toml").write_text('edition = "2026"\n' + body)
    return tmp_path


def test_config_accepts_cache_prices(tmp_path):
    c = load_config(write(tmp_path, LLM + "price_cache_read_per_mtok = 0.1\nprice_cache_write_per_mtok = 1.25\n"))
    m = c.models["m"]
    assert (m.price_cache_read_per_mtok, m.price_cache_write_per_mtok) == (0.1, 1.25)
    assert load_config(write(tmp_path, LLM)).models["m"].price_cache_read_per_mtok is None


def test_config_rejects_negative_or_misplaced_cache_price(tmp_path):
    with pytest.raises(ConfigError, match="price_cache_read_per_mtok"):
        load_config(write(tmp_path, LLM + "price_cache_read_per_mtok = -1\n"))
    onnx = '[models.o]\nprovider = "onnx"\npath = "m.onnx"\nonnx_library = "x"\nprice_per_call = 0\n'
    with pytest.raises(ConfigError) as exc:
        load_config(write(tmp_path, onnx + "price_cache_write_per_mtok = 1\n"))
    assert exc.value.diagnostic is not None and exc.value.diagnostic.code == "F112"
