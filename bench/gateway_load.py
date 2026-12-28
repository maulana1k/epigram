"""Gateway load benchmark: epigram gateway overhead with a mock provider (target p99 < 2 ms added).

100 concurrent clients (httpx, HTTP/1.1) each run 20 sequential streaming chat requests against an epigram app served by
uvicorn in a SEPARATE PROCESS (so the load generator and the server do not share a GIL). The app's model is a
`MockModel` installed with the public `ModelRegistry.override` API that emits 50 tokens, 20 ms apart.

Each client's FIRST request is excluded from the percentiles (the 100 clients start in the same instant; that
synchronized wave is reported separately as `ramp_wave_added_p99_ms`), so 100 x 19 requests are measured.
Added latency per request = total time - 50 x 20 ms. TTFT overhead = time to the first `delta` event - 20 ms.

Three variants run, because `asyncio.sleep` overshoots on every call and 50 sleeps accumulate that drift:
  baseline   a bare Starlette app with deadline-paced tokens (no epigram): the harness + uvicorn + timer floor
  epigram    the epigram app with a deadline-paced MockModel subclass (drift-free), the number to compare with the target
  epigram-sleep  the epigram app with the stock `MockModel(delay_s=0.02)` (includes sleep drift)

If epigram p99 added latency is >= 2 ms, a second run under cProfile prints the hottest Python functions.

    .venv/bin/python bench/gateway_load.py [--clients 100] [--requests 20]
"""

from __future__ import annotations

import argparse
import asyncio
import cProfile
import io
import os
import pstats
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as common

TOKENS = 50
DELAY_S = 0.02
EXPECTED_S = TOKENS * DELAY_S
BODY = {"messages": [{"role": "user", "content": "hello"}]}
TOML = """
[models.fast]
provider = "mock"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
"""


# --------------------------------------------------------------------------- server side (child process)
def _paced_model(name: str, cfg):
    """MockModel whose tokens are scheduled at absolute deadlines, so timer overshoot does not accumulate."""
    from epigram.models.mock import MockModel
    from epigram.types import Delta, Usage

    class PacedMock(MockModel):
        async def stream(self, messages, **opts):
            start = time.perf_counter()
            for i in range(TOKENS):
                wait = start + (i + 1) * DELAY_S - time.perf_counter()
                if wait > 0:
                    await asyncio.sleep(wait)
                yield Delta(text="tok ")
            yield Delta(finish_reason="stop", usage=Usage(tokens_in=1, tokens_out=TOKENS))

    return PacedMock(name, cfg)


def _serve_baseline(port: int) -> None:
    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import StreamingResponse
    from starlette.routing import Route

    async def chat(request):
        async def gen():
            start = time.perf_counter()
            for i in range(TOKENS):
                wait = start + (i + 1) * DELAY_S - time.perf_counter()
                if wait > 0:
                    await asyncio.sleep(wait)
                yield b'event: delta\ndata: {"text":"tok "}\n\n'
            yield b'event: done\ndata: {"finish_reason":"stop"}\n\n'

        return StreamingResponse(gen(), media_type="text/event-stream")

    async def health(request):
        from starlette.responses import PlainTextResponse

        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/chat", chat, methods=["POST"]), Route("/healthz", health)])
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)


def _serve_epigram(port: int, variant: str, key_file: Path, profile: str | None) -> None:
    import uvicorn
    from epigram.app import Epigram
    from epigram.models.mock import MockModel
    from epigram.runtime.auth import create_key
    from epigram.types import Delta, Usage

    root = key_file.parent
    app = Epigram(root, profile="dev")
    app.asgi()

    @app.on_startup
    async def install() -> None:
        cfg = app.config.models["fast"]
        if variant == "epigram":
            model = _paced_model("fast", cfg)
        else:
            script = [Delta(text="tok ") for _ in range(TOKENS)]
            script.append(Delta(finish_reason="stop", usage=Usage(tokens_in=1, tokens_out=TOKENS)))
            model = MockModel("fast", cfg, script=script, delay_s=DELAY_S)
        app.registry.override("fast", model)  # public override API
        raw, _ = await create_key(app.store, "bench", scope="admin")
        key_file.write_text(raw, encoding="utf-8")

    config = uvicorn.Config(app.asgi(), host="127.0.0.1", port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    if profile:
        # uvicorn re-raises SIGTERM after shutdown (the process dies before any `finally`), so dump in the shutdown hook.
        prof = cProfile.Profile()

        @app.on_shutdown
        async def dump_profile() -> None:
            prof.disable()
            prof.dump_stats(profile)

        prof.enable()
    server.run()


# --------------------------------------------------------------------------- client side
async def _one(client, headers: dict, attempts: int = 3) -> tuple[float, float]:
    """One streamed request. A transport error (connection reset or refused, pool timeout) under machine load is retried
    up to `attempts` times; the latency is timed from the first attempt, so a retry shows up as latency, not as a gap."""
    import httpx

    start = time.perf_counter()
    for attempt in range(attempts):
        first = None
        try:
            async with client.stream("POST", "/chat", json=BODY, headers=headers) as resp:
                if resp.status_code != 200:
                    await resp.aread()
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
                async for chunk in resp.aiter_bytes():
                    if first is None and b"event: delta" in chunk:
                        first = time.perf_counter()
            break
        except httpx.TransportError:
            if attempt == attempts - 1:
                raise
            await asyncio.sleep(0.05 * (attempt + 1))
    end = time.perf_counter()
    if first is None:
        raise RuntimeError("no delta event in the response")
    return end - start, first - start


def process_cpu_s(pid: int) -> float:
    """CPU time (user + sys, all threads) consumed so far by process `pid`, in seconds: /proc on Linux (clock-tick
    resolution), else `ps -o time=` (centiseconds on macOS)."""
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        fields = stat.read_text(encoding="ascii").rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")  # utime, stime (fields 14 and 15)
    out = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True, check=True).stdout.strip()
    seconds = 0.0
    for part in out.replace("-", ":").split(":"):  # [[dd-]hh:]mm:ss.cc
        seconds = seconds * 60 + float(part)
    return seconds


async def _load(port: int, key: str | None, clients: int, requests: int, server_pid: int | None = None) -> dict:
    """Warm up, then run the measured load. With `server_pid`, also report the server process CPU time consumed during
    the measured load (warm-up excluded) per request, in microseconds."""
    import httpx

    headers = {"Authorization": f"Bearer {key}"} if key else {}
    limits = httpx.Limits(max_connections=clients + 10, max_keepalive_connections=clients + 10)
    totals: list[float] = []
    ttfts: list[float] = []
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", limits=limits, timeout=120) as client:
        # warm up with the full concurrency: opens every connection and takes the first-request costs outside the
        # measurement (otherwise the connection storm of the first wave lands in p99)
        await asyncio.gather(*(_one(client, headers) for _ in range(clients)))

        ramp: list[float] = []  # each client's first request: all 100 start in the same instant

        async def worker() -> None:
            for i in range(requests):
                total, ttft = await _one(client, headers)
                if i == 0:
                    ramp.append(total)
                    continue
                totals.append(total)
                ttfts.append(ttft)

        cpu_before = process_cpu_s(server_pid) if server_pid else None
        start = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(clients)))
        wall = time.perf_counter() - start
        cpu_after = process_cpu_s(server_pid) if server_pid else None
    added = [(t - EXPECTED_S) * 1000 for t in totals]
    ttft_over = [(t - DELAY_S) * 1000 for t in ttfts]
    n = len(totals)
    cpu: dict = {}
    if cpu_before is not None and cpu_after is not None:
        served = len(totals) + len(ramp)  # every request of the measured phase, the ramp wave included
        cpu = {"server_cpu_s": round(cpu_after - cpu_before, 3),
               "server_cpu_us_per_request": round((cpu_after - cpu_before) * 1e6 / served, 1)}
    return {
        **cpu,
        "requests": n,
        "ramp_wave_added_p99_ms": round(common.pct([(t - EXPECTED_S) * 1000 for t in ramp], 0.99), 3),
        "wall_s": round(wall, 3),
        "requests_per_s": round(n / wall, 2),
        "added_ms": {q: round(common.pct(added, v), 3) for q, v in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99))},
        "ttft_overhead_ms": {q: round(common.pct(ttft_over, v), 3) for q, v in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99))},
    }


def run_variant(variant: str, clients: int, requests: int, profile: str | None = None) -> dict:
    port = common.free_port()
    script = str(Path(__file__).resolve())
    with tempfile.TemporaryDirectory(prefix="epigram-bench-gw-") as tmp:
        root = Path(tmp)
        key_file = root / "bench.key"
        args = [script, "--serve", variant, "--port", str(port), "--key-file", str(key_file)]
        key = None
        if variant != "baseline":
            common.write_app(root, TOML, "fast")
            if profile:
                args += ["--profile", profile]
        proc = common.spawn_server(args, port)
        try:
            if variant != "baseline":
                for _ in range(50):  # the key is written by the startup hook; /healthz answers after startup
                    if key_file.exists() and key_file.read_text(encoding="utf-8"):
                        break
                    time.sleep(0.1)
                key = key_file.read_text(encoding="utf-8")
            return asyncio.run(_load(port, key, clients, requests, server_pid=proc.pid))
        finally:
            common.stop(proc)


def table(results: dict[str, dict]) -> str:
    rows = ["| Variant | req/s | added p50 ms | added p95 ms | added p99 ms | TTFT overhead p50 ms | TTFT overhead p99 ms |",
            "|---|---|---|---|---|---|---|"]
    for name, r in results.items():
        a, t = r["added_ms"], r["ttft_overhead_ms"]
        rows.append(f"| {name} | {r['requests_per_s']} | {a['p50']} | {a['p95']} | {a['p99']} | {t['p50']} | {t['p99']} |")
    return "\n".join(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", choices=["baseline", "epigram", "epigram-sleep"], help="internal: run the server child")
    ap.add_argument("--port", type=int)
    ap.add_argument("--key-file", type=Path)
    ap.add_argument("--profile")
    ap.add_argument("--clients", type=int, default=100)
    ap.add_argument("--requests", type=int, default=20)
    ap.add_argument("--note", default=common.NOTE)
    args = ap.parse_args()

    if args.serve == "baseline":
        _serve_baseline(args.port)
        return 0
    if args.serve:
        _serve_epigram(args.port, args.serve, args.key_file, args.profile)
        return 0

    results = {}
    for variant in ("baseline", "epigram", "epigram-sleep"):
        print(f"running {variant}: {args.clients} clients x {args.requests} requests ...", flush=True)
        results[variant] = run_variant(variant, args.clients, args.requests)
    print()
    print(table(results))
    p99 = results["epigram"]["added_ms"]["p99"]
    floor = results["baseline"]["added_ms"]["p99"]
    for q in ("p50", "p95", "p99"):
        d = results["epigram"]["added_ms"][q] - results["baseline"]["added_ms"][q]
        print(f"epigram minus baseline, added {q}: {d:+.3f} ms")
    print(f"\nepigram p99 added {p99} ms (baseline floor {floor} ms; target < 2 ms): {'MET' if p99 < 2 else 'MISSED'}")

    profile_text = None
    if p99 >= 2:
        print("\np99 >= 2 ms: profiling the epigram server under the same load ...", flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            pfile = str(Path(tmp) / "server.prof")
            run_variant("epigram", args.clients, args.requests, profile=pfile)
            buf = io.StringIO()
            pstats.Stats(pfile, stream=buf).strip_dirs().sort_stats("tottime").print_stats(15)
            profile_text = buf.getvalue()
        print(profile_text)

    out = {
        "benchmark": "gateway_load", "date": common.today(), "note": args.note, "machine": common.machine(),
        "config": {"clients": args.clients, "requests_per_client": args.requests, "tokens": TOKENS,
                   "token_delay_ms": DELAY_S * 1000},
        "results": results, "target_p99_added_ms": 2.0, "target_met": p99 < 2, "profile_top_tottime": profile_text,
    }
    path = common.write_json(f"gateway-{common.today()}.json", out)
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
