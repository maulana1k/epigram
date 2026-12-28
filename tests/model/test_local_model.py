"""LocalModel on the embedded engine (model-gated, see conftest.py)."""

from __future__ import annotations

import asyncio
import math
import time

from epigram.config import ModelConfig
from epigram.models.local import LocalModel
from epigram.types import Delta, Message


def local_model(path, **overrides) -> LocalModel:
    cfg = ModelConfig(provider="local", path=path, price_in_per_mtok=0, price_out_per_mtok=0, **overrides)
    return LocalModel("local", cfg)


def msgs(text: str) -> list[Message]:
    return [Message(role="system", content="You are a helpful assistant."), Message(role="user", content=text)]


def test_local_stream_yields_text_and_usage(test_model):
    async def main():
        m = local_model(test_model)
        await m.start()
        try:
            assert m.loaded and m.load_error is None and m.info()["n_vocab"] > 0
            messages = msgs("Name three primary colors.")
            deltas: list[Delta] = [d async for d in m.stream(messages, temperature=0, max_tokens=32)]
            text = "".join(d.text for d in deltas)
            assert text.strip()
            assert all(d.finish_reason is None for d in deltas[:-1])
            last = deltas[-1]
            assert last.finish_reason in ("stop", "length") and last.text == ""
            assert last.usage.tokens_in == m.estimate_tokens(messages)  # exact count
            assert 0 < last.usage.tokens_out <= 32 and last.usage.tokens_cached == 0
            assert not last.usage.estimated
            comp = await m.complete(messages, temperature=0, max_tokens=32)
            assert comp.text == text and comp.model == "local" and comp.cost_usd == 0
        finally:
            await m.aclose()
        assert not m.loaded

    asyncio.run(main())


def test_local_cancel_on_aclose(test_model):
    async def main():
        m = local_model(test_model, max_seqs=1)
        await m.start()
        try:
            agen = m.stream(msgs("Write a very long story about a dragon."), temperature=0, max_tokens=2000)
            seen = 0
            async for d in agen:
                seen += bool(d.text)
                if seen >= 3:
                    break
            await agen.aclose()  # client disconnect
            assert m._handle._streams == {}
            deadline = time.monotonic() + 5
            while m.stats()["active"] and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert m.stats()["active"] == 0  # the sequence was freed, not run to 2000 tokens
            # The only slot serves the next request.
            comp = await m.complete(msgs("Say hello."), temperature=0, max_tokens=8)
            assert comp.text and comp.usage.tokens_out <= 8
        finally:
            await m.aclose()

    asyncio.run(main())


def test_local_16_concurrent_streams(test_model):
    async def main():
        m = local_model(test_model, max_seqs=16)
        await m.start()
        try:
            topics = [f"topic number {i}" for i in range(16)]
            comps = await asyncio.gather(
                *(m.complete(msgs(f"Write one sentence about {t}."), temperature=0, max_tokens=32) for t in topics)
            )
            for c in comps:
                assert c.text.strip() and c.finish_reason in ("stop", "length")
                assert c.usage.tokens_in > 0 and 0 < c.usage.tokens_out <= 32
            assert m.stats()["active"] == 0 and m._handle._streams == {}
        finally:
            await m.aclose()

    asyncio.run(main())


def test_local_embed_dims(embed_model):
    async def main():
        m = local_model(embed_model, embedding=True)
        await m.start()
        try:
            vecs = await m.embed(["hello world", "a second, longer sentence about embeddings"])
            assert len(vecs) == 2
            for v in vecs:
                assert len(v) == m.info()["n_embd"]
                assert math.isclose(math.sqrt(sum(x * x for x in v)), 1.0, rel_tol=1e-3)
        finally:
            await m.aclose()

    asyncio.run(main())


def test_no_event_loop_blocking(test_model):
    """A 1 ms ticker keeps ticking within 5 ms of its schedule during a 256-token generation."""

    async def main():
        m = local_model(test_model)
        await m.start()
        try:
            await m.complete(msgs("Say hi."), temperature=0, max_tokens=4)  # warm-up (Metal pipelines)
            lateness: list[float] = []
            stop = asyncio.Event()

            async def ticker():
                while not stop.is_set():
                    t0 = time.perf_counter()
                    await asyncio.sleep(0.001)
                    lateness.append(time.perf_counter() - t0 - 0.001)

            task = asyncio.create_task(ticker())
            await asyncio.sleep(0.01)
            lateness.clear()
            prompt = msgs("Write a very long and detailed story about a lighthouse keeper. Do not stop early.")
            comp = await m.complete(prompt, temperature=0, max_tokens=256)
            stop.set()
            await task
            worst = max(lateness)
            print(f"ticks {len(lateness)}, tokens {comp.usage.tokens_out}, worst lateness {worst * 1000:.2f} ms")
            assert comp.usage.tokens_out >= 128
            assert len(lateness) > 50
            assert worst < 0.005
        finally:
            await m.aclose()

    asyncio.run(main())


def test_short_prompt_reused_per_tenant(test_model):
    """A repeated prompt under one 64-token block skips its prefill, but never with another tenant's cells."""
    async def main():
        m = local_model(test_model)
        await m.start()
        try:
            async def cached(tenant: str) -> tuple[int, int]:
                messages = msgs("Name a colour.")
                u = (await m.complete(messages, temperature=0, max_tokens=4, prefix_scope=tenant)).usage
                return u.tokens_cached, u.tokens_in

            first, n = await cached("a")
            assert first == 0 and n < 64
            assert await cached("a") == (n - 1, n)
            assert await cached("b") == (0, n)
            assert await cached("") == (0, n)
            assert await cached("b") == (n - 1, n)
        finally:
            await m.aclose()

    asyncio.run(main())
