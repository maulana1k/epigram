"""PII, BYOK and cache micro-benchmarks for the performance gate. Prints one JSON object per benchmark.

    .venv/bin/python bench/m4_bench.py pii      # pii_redact_4k: p50 of epigram.pii.redact on a 4 KiB mixed prompt
    .venv/bin/python bench/m4_bench.py byok     # byok_cpu_ratio: tenant-key request CPU / env-key request CPU
    .venv/bin/python bench/m4_bench.py cache    # cache_hit_cpu_ratio: exact-cache hit CPU / bare Starlette
    .venv/bin/python bench/m4_bench.py          # all of them, one JSON line each

`pii`: the prompt is synthetic prose with one of each detector kind (reserved domains, made-up numbers with valid
checksums), repeated to 4096 UTF-8 bytes. The time is per call through the public Python API (`epigram.pii.redact`,
including the str/UTF-8 conversion), p50 over batches.

`byok`: two apps in one process, identical except `key_source` ("env" or "tenant"), each a real Epigram app (auth,
limits, budgets, traces, event log, redacted records) whose OpenAI-compatible upstream is an in-process
`httpx.MockTransport` answering a short stream, so both sides pay the same upstream cost. Interleaved rounds; each
round measures process CPU time (`time.process_time`) per request for both apps; the result is the median of the
per-round ratios. Decrypted tenant keys are cached for `[byok] cache_ttl_s`, which is what this checks.
All keys are generated per run.

`cache`: server process CPU time per request (user + sys, from the OS) of an epigram app whose
`@chat` route has `@cache(ttl="1h")` (mock model, uvicorn in a child process, 10 concurrent keep-alive HTTP clients
repeating one identical JSON chat request; after the first, every request is a hit: auth, limits, cache lookup,
record, replay, no model call), divided by the CPU per request of the bare Starlette floor of the gateway benchmark
(`gateway_load.py` baseline: the streamed 50-token chat answer a hit replaces, the same denominator as
`gateway_cpu_vs_floor`). Median of the per-round ratios over interleaved rounds. Also reported, not gated: the ratio
to a bare Starlette app that answers with one constant JSON body (`json_floor_ratio`), which measures the whole gateway
(auth, limits, budgets, records) against a handler that does nothing.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import statistics
import sys
import tempfile
import time
from pathlib import Path

PROMPT_BYTES = 4096
# One of each kind; every value is synthetic (reserved example domain, made-up region/prefix 99, unassigned IBAN
# country code, fictional-use phone block, test-style card with a computed Luhn digit, fake key marker).
SAMPLE = (
    "Halo tim support, saya mau tanya soal tagihan bulan ini. Email saya test+budi@example.net dan nomor HP "
    "+44 20 7946 0786. Kartu 5424501645593371 sudah dipakai, NIK 9946542604415789, NPWP 99.328.357.9-700.819, "
    "rekening XQ56 MKXN QCO6 A3OD, dan token sk-FAKEturifMAYCFFeEqJwhrozJBEL jangan dibagikan. Terima kasih banyak "
    "atas bantuannya, ditunggu kabar selanjutnya ya. "
)


def mixed_prompt(size: int = PROMPT_BYTES) -> str:
    text = ""
    while len((text + SAMPLE).encode()) <= size:
        text += SAMPLE
    filler = "x" * (size - len(text.encode()))
    return text + filler


def bench_pii(batches: int = 400, per_batch: int = 20) -> dict:
    from epigram import pii

    text = mixed_prompt()
    redacted, counts = pii.redact(text)
    assert set(counts) == {"email", "phone", "card", "nik", "npwp", "iban", "secret"}, counts
    for _ in range(200):  # warm up
        pii.redact(text)
    times = []
    for _ in range(batches):
        t0 = time.perf_counter()
        for _ in range(per_batch):
            pii.redact(text)
        times.append((time.perf_counter() - t0) / per_batch * 1e6)
    return {"pii_redact_4k_us": round(statistics.median(times), 2), "p90_us": round(sorted(times)[int(0.9 * len(times))], 2),
            "bytes": len(text.encode()), "matches": sum(counts.values()), "redacted_bytes": len(redacted.encode())}


TOML = """
edition = "2026"

[providers.openai]
api_key_env = "EPIGRAM_BENCH_APP_KEY"
base_url = "https://example.test/v1"

[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
key_source = "{source}"

[limits.default]
requests_per_min = 1000000
tokens_per_min = 100000000
budget_usd_per_day = 1000000.0
budget_usd_per_month = 10000000.0
"""

ROUTE = """
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""

SSE = (
    b'data: {"id":"c1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"role":"assistant","content":"Hello"}}]}\n\n'
    b'data: {"id":"c1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":" there!"},"finish_reason":"stop"}],'
    b'"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}\n\n'
    b"data: [DONE]\n\n"
)


def _app(parent: Path, source: str):
    import httpx
    from epigram import Epigram
    from epigram.models.openai_compat import OpenAICompatModel

    root = parent / source
    (root / "app/routes").mkdir(parents=True)
    (root / "epigram.toml").write_text(TOML.format(source=source))
    (root / "app/routes/chat.py").write_text(ROUTE)
    app = Epigram(root, profile="test")
    http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=SSE)))
    return app, http, OpenAICompatModel


def bench_byok(rounds: int = 9, requests: int = 300) -> dict:
    os.environ["EPIGRAM_BENCH_APP_KEY"] = "sk-bench-" + secrets.token_hex(16)
    os.environ["EPIGRAM_MASTER_KEY"] = base64.b64encode(os.urandom(32)).decode()
    from epigram.byok import MasterKeyring, Secret, SqliteSecretStore
    from epigram.runtime.auth import create_key
    from starlette.testclient import TestClient

    body = {"messages": [{"role": "user", "content": "Say hello"}], "stream": False}
    with tempfile.TemporaryDirectory(prefix="epigram-byok-bench-") as tmp:
        clients = {}
        stack = []
        for source in ("env", "tenant"):
            app, http, model_cls = _app(Path(tmp), source)
            client = TestClient(app.asgi())
            client.__enter__()
            stack.append(client)
            raw, rec = client.portal.call(create_key, app.store, "acme", "api", "default")
            app.registry.override("fast", model_cls("fast", app.config.models["fast"], app.registry._pcfgs["fast"], http))
            if source == "tenant":
                ring = MasterKeyring.from_env(app.config.byok, os.environ)
                tenant_key = Secret("sk-bench-tenant-" + secrets.token_hex(16))
                client.portal.call(SqliteSecretStore(app.store, ring).put, rec.tenant_id, "openai", tenant_key)
            headers = {"Authorization": f"Bearer {raw}"}
            for _ in range(50):  # warm up (and fill the decrypted-key cache)
                r = client.post("/chat", json=body, headers=headers)
                assert r.status_code == 200, r.text
            clients[source] = (client, headers)

        def cpu_per_request(source: str) -> float:
            client, headers = clients[source]
            t0 = time.process_time()
            for _ in range(requests):
                client.post("/chat", json=body, headers=headers)
            return (time.process_time() - t0) / requests * 1e6

        ratios, env_us, tenant_us = [], [], []
        for i in range(rounds):
            order = ("env", "tenant") if i % 2 == 0 else ("tenant", "env")
            got = {s: cpu_per_request(s) for s in order}
            env_us.append(got["env"])
            tenant_us.append(got["tenant"])
            ratios.append(got["tenant"] / got["env"])
        for client in stack:
            client.__exit__(None, None, None)
    return {"byok_cpu_ratio": round(statistics.median(ratios), 4), "ratios": [round(r, 4) for r in ratios],
            "env_cpu_us_per_request": round(statistics.median(env_us), 1),
            "tenant_cpu_us_per_request": round(statistics.median(tenant_us), 1)}


CACHE_ROUTE = """
from epigram import Chat, Context, cache, chat, stream


@chat(model="fast")
@cache(ttl="1h")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
"""
CACHE_MODELS = """
edition = "2026"

[models.fast]
provider = "mock"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
"""
CACHE_BODY = {"messages": [{"role": "user", "content": "What are your opening hours?"}], "stream": False}
# About the size of an epigram JSON chat answer; the floor serves it as a constant.
FLOOR_BODY = {"text": "Hello from mock", "finish_reason": "stop", "model": "fast",
              "usage": {"tokens_in": 6, "tokens_out": 3, "units": 0.0}, "cost_usd": 0.0, "cache": "exact"}


def _serve_cache(variant: str, port: int, root: Path) -> None:
    import uvicorn

    if variant == "floor":
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse, PlainTextResponse
        from starlette.routing import Route

        async def chat(request):
            await request.body()
            return JSONResponse(FLOOR_BODY)

        async def health(request):
            return PlainTextResponse("ok")

        app = Starlette(routes=[Route("/chat", chat, methods=["POST"]), Route("/healthz", health)])
    else:
        from epigram import Epigram
        from epigram.runtime.auth import create_key

        epigram = Epigram(root, profile="dev")
        epigram.asgi()

        @epigram.on_startup
        async def install() -> None:
            raw, _ = await create_key(epigram.store, "bench", scope="admin")
            (root / "bench.key").write_text(raw, encoding="utf-8")

        app = epigram.asgi()
    uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)).run()


async def _hit_load(port: int, key: str | None, clients: int, requests: int, pid: int) -> float:
    """Server CPU microseconds per request over `clients` x `requests` identical requests (one warm-up request each
    first, so the measured ones are all cache hits)."""
    import asyncio

    import httpx

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from gateway_load import process_cpu_s

    headers = {"Authorization": f"Bearer {key}"} if key else {}
    limits = httpx.Limits(max_connections=clients + 2, max_keepalive_connections=clients + 2)
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", limits=limits, timeout=60) as client:
        async def one() -> None:
            resp = await client.post("/chat", json=CACHE_BODY, headers=headers)
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")

        await one()  # the miss that fills the cache
        await asyncio.gather(*(one() for _ in range(clients * 5)))  # warm connections and code paths

        async def worker() -> None:
            for _ in range(requests):
                await one()

        before = process_cpu_s(pid)
        await asyncio.gather(*(worker() for _ in range(clients)))
        return (process_cpu_s(pid) - before) * 1e6 / (clients * requests)


def bench_cache(rounds: int = 3, clients: int = 10, requests: int = 400) -> dict:
    import asyncio

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import _common as common
    import gateway_load

    ratios, json_ratios, floor_us, json_us, epigram_us = [], [], [], [], []
    with tempfile.TemporaryDirectory(prefix="epigram-cache-bench-") as tmp:
        root = Path(tmp)
        common.write_app(root, CACHE_MODELS, "fast")
        (root / "app/routes/chat.py").write_text(CACHE_ROUTE, encoding="utf-8")
        script = str(Path(__file__).resolve())

        def run(variant: str) -> float:
            port = common.free_port()
            proc = common.spawn_server([script, "serve-cache", variant, str(port), str(root)], port)
            try:
                key = None
                if variant == "epigram":
                    for _ in range(50):
                        key_file = root / "bench.key"
                        if key_file.exists() and key_file.read_text(encoding="utf-8"):
                            break
                        time.sleep(0.1)
                    key = (root / "bench.key").read_text(encoding="utf-8")
                return asyncio.run(_hit_load(port, key, clients, requests, proc.pid))
            finally:
                common.stop(proc)

        for i in range(rounds):
            order = ("floor", "epigram") if i % 2 == 0 else ("epigram", "floor")
            got = {v: run(v) for v in order}
            stream_floor = gateway_load.run_variant("baseline", 100, 20)["server_cpu_us_per_request"]
            json_us.append(got["floor"])
            epigram_us.append(got["epigram"])
            floor_us.append(stream_floor)
            ratios.append(got["epigram"] / stream_floor)
            json_ratios.append(got["epigram"] / got["floor"])
    return {"cache_hit_cpu_ratio": round(statistics.median(ratios), 4), "ratios": [round(r, 4) for r in ratios],
            "floor_stream_cpu_us_per_request": round(statistics.median(floor_us), 1),
            "epigram_hit_cpu_us_per_request": round(statistics.median(epigram_us), 1),
            "json_floor_cpu_us_per_request": round(statistics.median(json_us), 1),
            "json_floor_ratio": round(statistics.median(json_ratios), 4)}


BENCHES = {"pii": bench_pii, "byok": bench_byok, "cache": bench_cache}


def main() -> int:
    if sys.argv[1:2] == ["serve-cache"]:  # internal: the server child of `cache`
        _serve_cache(sys.argv[2], int(sys.argv[3]), Path(sys.argv[4]))
        return 0
    if len(sys.argv) > 2 or not set(sys.argv[1:]) <= set(BENCHES):
        print(__doc__, file=sys.stderr)
        return 2
    for which in sys.argv[1:] or BENCHES:  # `make bench` runs every script without arguments
        print(json.dumps(BENCHES[which]()), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
