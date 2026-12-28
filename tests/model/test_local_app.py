"""Local models inside an Epigram app (model-gated, see conftest.py). Real SQLite and event log under tmp_path."""

from __future__ import annotations

import asyncio
import json
import textwrap
from pathlib import Path

import httpx
from epigram.errors import UpstreamError
from epigram.runtime.auth import create_key
from epigram.testing import make_mock, running_app

LIMITS = """
[limits.default]
requests_per_min = 1000
tokens_per_min = 10000000
budget_usd_per_day = 100.0
budget_usd_per_month = 1000.0
"""

CHAT_ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="{model}", temperature=0)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

EMBED_ROUTE = """
from epigram import Context, EmbedRequest, embed


@embed(model="emb")
async def post(req: EmbedRequest, ctx: Context) -> list[list[float]]:
    return await ctx.model.embed(req.input)
"""


def local_toml(path: Path, name: str = "local", extra: str = "") -> str:
    return f"""
[models.{name}]
provider = "local"
path = "{path}"
n_ctx = 4096
max_seqs = 4
price_in_per_mtok = 0
price_out_per_mtok = 0
{extra}
"""


def write_app(root: Path, toml: str, routes: dict[str, str]) -> Path:
    for d in ("app", "app/routes", "app/services"):
        (root / d).mkdir(parents=True, exist_ok=True)
        (root / d / "__init__.py").touch()
    (root / "epigram.toml").write_text(textwrap.dedent(toml), encoding="utf-8")
    for rel, src in routes.items():
        (root / rel).write_text(textwrap.dedent(src), encoding="utf-8")
    return root


def client_for(app, raw_key: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.asgi()),
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {raw_key}"},
        timeout=120,
    )


def sse(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        lines = dict(line.split(": ", 1) for line in block.split("\n") if ": " in line)
        out.append((lines.get("event"), json.loads(lines["data"])))
    return out


def chat_body(text: str, system: str | None = None, **extra) -> dict:
    messages = [{"role": "system", "content": system}] if system else []
    return {"messages": [*messages, {"role": "user", "content": text}], **extra}


def test_chat_route_with_local_model_streams(tmp_path, test_model):
    root = write_app(tmp_path / "app", local_toml(test_model) + LIMITS,
                     {"app/routes/chat.py": CHAT_ROUTE.format(model="local")})

    async def main():
        async with running_app(root, data_dir=tmp_path / "data") as app:
            assert await app.readiness() == []
            assert app.registry.status()["local"] == {"loaded": True, "error": None}
            raw, _ = await create_key(app.store, "acme", scope="admin")
            async with client_for(app, raw) as c:
                r = await c.post("/chat", json=chat_body("Name three primary colors.", max_tokens=24))
                assert r.status_code == 200, r.text
                events = sse(r.text)
                deltas = [d["text"] for e, d in events if e == "delta"]
                assert deltas and "".join(deltas).strip()
                event, done = events[-1]
                assert event == "done" and done["finish_reason"] in ("stop", "length")
                assert done["usage"]["tokens_in"] > 0 and 0 < done["usage"]["tokens_out"] <= 24
                assert done["usage"]["estimated"] is False and done["cost_usd"] == 0
                ready = await c.get("/readyz")
                assert ready.status_code == 200
                metrics = (await c.get("/metrics")).text
                for name in ("epigram_engine_active", "epigram_engine_queued", "epigram_engine_prefix_hits_total",
                             "epigram_engine_decode_tokens_per_second"):
                    assert f'{name}{{model="local"}}' in metrics, name
                assert 'epigram_engine_active{model="local"} 0' in metrics
            info = app.registry.engine_info("local")
            assert info["loaded"] and info["info"]["n_vocab"] > 0 and info["system_info"]
            assert info["stats"]["tokens_generated"] > 0

    asyncio.run(main())


def test_fallback_hosted_to_local(tmp_path, test_model):
    toml = """
[models.fast]
provider = "mock"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
fallback = ["local"]
""" + local_toml(test_model) + LIMITS
    root = write_app(tmp_path / "app", toml, {"app/routes/chat.py": CHAT_ROUTE.format(model="fast")})

    async def main():
        async with running_app(root, data_dir=tmp_path / "data") as app:
            make_mock(app, "fast", fail=UpstreamError("upstream down", retryable=True))
            raw, _ = await create_key(app.store, "acme")
            async with client_for(app, raw) as c:
                r = await c.post("/chat", json=chat_body("Say hello.", max_tokens=8, stream=False))
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["model"] == "local" and body["text"].strip()
                assert body["usage"]["estimated"] is False and body["usage"]["tokens_out"] <= 8

    asyncio.run(main())


def long_system_prompt() -> str:
    s = "You are a support assistant for a fictional hardware store. Policy handbook follows.\n"
    for i in range(1, 49):
        s += (f"Rule {i}: items in aisle {i % 17} may be returned within {7 + i % 23} days with a receipt; "
              f"staff code {1000 + i * 37}.\n")
    return s


def test_prefix_scope_is_tenant(tmp_path, test_model):
    root = write_app(tmp_path / "app", local_toml(test_model) + LIMITS,
                     {"app/routes/chat.py": CHAT_ROUTE.format(model="local").replace(
                         "temperature=0", "temperature=0, unsafe_client_system=True")})
    body = chat_body("Can I return a hammer from aisle 3 after 10 days?", system=long_system_prompt(),
                     max_tokens=4, stream=False)

    async def main():
        async with running_app(root, data_dir=tmp_path / "data") as app:
            raw_a, _ = await create_key(app.store, "tenant-a")
            raw_b, _ = await create_key(app.store, "tenant-b")
            async with client_for(app, raw_a) as a, client_for(app, raw_b) as b:
                cold = (await a.post("/chat", json=body)).json()
                warm = (await a.post("/chat", json=body)).json()
                other = (await b.post("/chat", json=body)).json()
            assert cold["usage"]["tokens_in"] > 1024
            assert cold["usage"]["tokens_cached"] == 0
            assert warm["usage"]["tokens_cached"] >= 1024  # same tenant: prefix reused
            assert other["usage"]["tokens_cached"] == 0  # another tenant never hits tenant-a's prefix
            assert warm["text"] == cold["text"]

    asyncio.run(main())


def test_embed_route_local(tmp_path, embed_model):
    root = write_app(tmp_path / "app", local_toml(embed_model, name="emb", extra="embedding = true") + LIMITS,
                     {"app/routes/embed.py": EMBED_ROUTE})

    async def main():
        async with running_app(root, data_dir=tmp_path / "data") as app:
            raw, _ = await create_key(app.store, "acme")
            n_embd = app.registry.engine_info("emb")["info"]["n_embd"]
            async with client_for(app, raw) as c:
                r = await c.post("/embed", json={"input": ["hello", "world"]})
                assert r.status_code == 200, r.text
                vecs = r.json()["embeddings"]
                assert len(vecs) == 2 and all(len(v) == n_embd for v in vecs)

    asyncio.run(main())
