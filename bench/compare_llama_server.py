"""Epigram vs llama-server on the same GGUF, same machine.

Three subjects, run one at a time (never together, they would fight for the GPU):
  epigram-engine    epigram's C++ engine driven directly through `epigram._core` (no HTTP, no Python gateway)
  epigram-http      an epigram app (create_app under uvicorn, `provider = "local"` model) driven over HTTP, streaming POST /chat
  llama-server      build/bench-server/bin/llama-server (`make bench-server`), streaming POST /v1/chat/completions

Scenarios (all greedy: temperature 0, top_k 1 where the API allows it):
  single   one stream, 256 max tokens, 5 runs after a warm-up run, median decode tokens/s
  conc16   16 concurrent clients x 128 max tokens (16 different prompts), median of 3 rounds, aggregate tokens/s
  prefix   ~1,500-token system prompt + short question; cold TTFT (median of 3 distinct fresh prompts) vs warm TTFT
           (median of 5 repeats of the first prompt with a different short question each time)
  short    TTFT of short prompts, new and repeated apart: 9 prompts never sent before, each followed by an exact repeat
           (one at a time), then 3 rounds of 16 never-sent prompts at once, each followed by the same 16 again.
           `single` and `conc16` repeat their prompts after a warm-up, so their TTFT is a repeated-prompt TTFT.

Fairness (see docs/content/contributing/benchmarks.md):
  * epigram `n_ctx` is ONE shared KV pool, llama-server `-c` is split across `-np` slots. Both get the same total KV
    (`EPIGRAM_BENCH_CTX_PER_SLOT` x 16 = 32,768 cells by default): epigram n_ctx = 32768, llama-server -c 32768 -np 16
    (2,048 per slot). No scenario needs more than 2,048 tokens in one sequence, so no request is limited by the split.
  * same threads (`EPIGRAM_BENCH_THREADS`, default 4), all layers on the GPU (Metal) for both.
  * epigram cannot force exactly N tokens (no ignore-eos), so neither side forces it. The prompts make a 0.5B model keep
    writing; tokens/s is computed from the real token counts each server reports, and any run that stopped early is
    listed in the output.
  * decode tokens/s = (tokens_out - 1) / (end - first token); aggregate tokens/s = sum(tokens_out) / (last end - start).

    EPIGRAM_BENCH_MODEL=/abs/path/model.gguf .venv/bin/python bench/compare_llama_server.py [--only single,conc16,prefix,short]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as common

ROOT = common.BENCH_DIR.parent
SERVER_BIN = ROOT / "build" / "bench-server" / "bin" / "llama-server"
SLOTS = 16
SINGLE_TOKENS, SINGLE_RUNS = 256, 5
CONC_TOKENS, CONC_ROUNDS = 128, 3
PREFIX_TOKENS, PREFIX_WARM, PREFIX_COLD = 16, 5, 3
SHORT_TOKENS, SHORT_PROMPTS, SHORT_ROUNDS = 16, 9, 3
SYSTEM_TARGET_TOKENS = 1500
TOPICS = ["a lighthouse keeper", "a dragon who hates fire", "a robot learning to paint", "a mountain village in winter",
          "a detective on Mars", "a baker who can talk to bread", "a ship lost in fog", "a tiny library under the sea",
          "a clockmaker in a floating city", "a fox who becomes a king", "the last train of the night",
          "a garden that grows music", "a pirate afraid of water", "a moon explorer", "a cat who runs a hotel",
          "a desert caravan"]
STORY = "Write a very long, detailed story about {topic}. Keep writing and do not stop before at least 1500 words."
QUESTIONS = ["What is rule 7 about?", "Summarize rule 12 in one line.", "Which rule mentions the harbor?",
             "List the first rule.", "What does rule 30 say?", "Is there a rule about lanterns?",
             "Name a rule about weather.", "What is the shortest rule?"]


# --------------------------------------------------------------------------- prompts
def system_prompt(engine, tag: str) -> str:
    """A system prompt of about SYSTEM_TARGET_TOKENS tokens (counted by the model's own tokenizer incl. template)."""
    lines = [f"Handbook {tag}. Follow every rule below exactly when you answer."]
    n = 0
    while True:
        n += 1
        lines.append(f"Rule {n} of handbook {tag}: when a visitor asks about item {n * 7 + len(tag)}, answer politely, "
                     f"mention the {['harbor', 'lantern', 'garden', 'bridge', 'market'][n % 5]} office, and keep the reply short.")
        text = "\n".join(lines)
        if int(engine.count_chat_tokens([("system", text), ("user", QUESTIONS[0])])) >= SYSTEM_TARGET_TOKENS:
            return text


# --------------------------------------------------------------------------- result records
class Run:
    """One streamed request: timings are seconds from `t0` (perf_counter), tokens as reported by the subject."""

    def __init__(self, t0: float):
        self.t0 = t0
        self.first: float | None = None
        self.end: float | None = None
        self.tokens_out = 0
        self.tokens_in = 0
        self.tokens_cached = 0
        self.finish = ""

    @property
    def ttft_ms(self) -> float:
        return ((self.first or self.end or self.t0) - self.t0) * 1000

    @property
    def decode_tps(self) -> float:
        if self.first is None or self.end is None or self.tokens_out < 2 or self.end <= self.first:
            return float("nan")
        return (self.tokens_out - 1) / (self.end - self.first)


# --------------------------------------------------------------------------- drivers (each returns list[Run])
def engine_driver(engine):
    from epigram import _core

    fd = engine.notify_fd()

    def run(jobs: list[tuple[list[tuple[str, str]], int]]) -> list[Run]:
        t0 = time.perf_counter()
        runs: dict[int, tuple[Run, object]] = {}
        for msgs, max_tokens in jobs:
            s = engine.submit_chat(msgs, temperature=0.0, top_k=1, seed=1, max_tokens=max_tokens, prefix_scope="")
            runs[s.id] = (Run(t0), s)
        pending = set(runs)
        last_progress = time.perf_counter()
        while pending:
            if time.perf_counter() - last_progress > 120:
                raise RuntimeError("engine made no progress for 120 s")
            select.select([fd], [], [], 1.0)
            for sid in engine.take_ready():  # drains the notifier; every ready stream is read until empty
                if sid not in runs:
                    continue
                run_, stream = runs[sid]
                for kind, payload in stream.read_all():
                    now = time.perf_counter()
                    last_progress = now
                    if kind == _core.FRAME_TEXT:
                        if run_.first is None:
                            run_.first = now
                    elif kind == _core.FRAME_DONE:
                        run_.end = now
                        res = json.loads(payload)
                        run_.tokens_out, run_.tokens_in = int(res["tokens_out"]), int(res["tokens_in"])
                        run_.tokens_cached, run_.finish = int(res["tokens_cached"]), res["finish"]
                        pending.discard(sid)
                    else:
                        raise RuntimeError(f"engine error: {payload.decode(errors='replace')}")
        return [runs[sid][0] for sid in runs]

    return run


async def _epigram_http_one(client, msgs, max_tokens, headers) -> Run:
    r = Run(time.perf_counter())
    body = {"messages": [{"role": ro, "content": c} for ro, c in msgs], "max_tokens": max_tokens}
    async with client.stream("POST", "/chat", json=body, headers=headers) as resp:
        if resp.status_code != 200:
            await resp.aread()
            raise RuntimeError(f"epigram HTTP {resp.status_code}: {resp.text[:300]}")
        event = None
        async for line in resp.aiter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                now = time.perf_counter()
                data = json.loads(line[6:])
                if event == "delta" and r.first is None:
                    r.first = now
                elif event == "done":
                    r.end = now
                    u = data["usage"]
                    r.tokens_out, r.tokens_in, r.tokens_cached = u["tokens_out"], u["tokens_in"], u.get("tokens_cached", 0)
                    r.finish = data.get("finish_reason", "")
                elif event == "error":
                    raise RuntimeError(f"epigram stream error: {data}")
    return r


async def _llama_one(client, msgs, max_tokens, model_name) -> Run:
    r = Run(time.perf_counter())
    body = {"model": model_name, "stream": True, "stream_options": {"include_usage": True}, "max_tokens": max_tokens,
            "temperature": 0, "top_k": 1, "seed": 1, "cache_prompt": True,
            "messages": [{"role": ro, "content": c} for ro, c in msgs]}
    async with client.stream("POST", "/v1/chat/completions", json=body) as resp:
        if resp.status_code != 200:
            await resp.aread()
            raise RuntimeError(f"llama-server HTTP {resp.status_code}: {resp.text[:300]}")
        async for line in resp.aiter_lines():
            if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                continue
            now = time.perf_counter()
            data = json.loads(line[6:])
            for ch in data.get("choices") or []:
                delta = ch.get("delta") or {}
                if (delta.get("content") or delta.get("reasoning_content")) and r.first is None:
                    r.first = now
                if ch.get("finish_reason"):
                    r.finish = ch["finish_reason"]
            if data.get("usage"):
                r.tokens_out = data["usage"]["completion_tokens"]
                r.tokens_in = data["usage"]["prompt_tokens"]
            t = data.get("timings") or {}
            r.tokens_cached = int(t.get("cache_n", r.tokens_cached) or 0)
            if r.finish:
                r.end = now
        r.end = time.perf_counter()  # after the usage chunk
    return r


def http_driver(kind: str, port: int, key: str | None):
    import httpx

    def run(jobs) -> list[Run]:
        async def main():
            limits = httpx.Limits(max_connections=64)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", limits=limits, timeout=300) as client:
                if kind == "epigram-http":
                    headers = {"Authorization": f"Bearer {key}"}
                    return await asyncio.gather(*(_epigram_http_one(client, m, n, headers) for m, n in jobs))
                return await asyncio.gather(*(_llama_one(client, m, n, "bench") for m, n in jobs))

        return list(asyncio.run(main()))

    return run


# --------------------------------------------------------------------------- scenarios
def scenario_single(drive, out: dict) -> None:
    job = [([("user", STORY.format(topic=TOPICS[0]))], SINGLE_TOKENS)]
    drive(job)  # warm-up (shaders, caches), discarded
    runs = [drive(job)[0] for _ in range(SINGLE_RUNS)]
    out["single"] = {
        "max_tokens": SINGLE_TOKENS, "runs": SINGLE_RUNS,
        "decode_tps_runs": [round(r.decode_tps, 2) for r in runs],
        "decode_tps_median": round(common.median([r.decode_tps for r in runs]), 2),
        "tokens_out_runs": [r.tokens_out for r in runs],
        "ttft_ms_median": round(common.median([r.ttft_ms for r in runs]), 1),
        "finish": sorted({r.finish for r in runs}),
    }


def scenario_conc(drive, out: dict) -> None:
    jobs = [([("user", STORY.format(topic=t))], CONC_TOKENS) for t in TOPICS]
    drive(jobs)  # warm-up round, discarded
    rounds = []
    for _ in range(CONC_ROUNDS):
        t0 = time.perf_counter()
        runs = drive(jobs)
        wall = max(r.end for r in runs) - t0
        rounds.append((sum(r.tokens_out for r in runs) / wall, runs))
    out["conc16"] = {
        "clients": SLOTS, "max_tokens": CONC_TOKENS, "rounds": CONC_ROUNDS,
        "aggregate_tps_rounds": [round(a, 2) for a, _ in rounds],
        "aggregate_tps_median": round(common.median([a for a, _ in rounds]), 2),
        "tokens_out_per_round": [sum(r.tokens_out for r in runs) for _, runs in rounds],
        "ttft_ms_median_per_round": [round(common.median([r.ttft_ms for r in runs]), 1) for _, runs in rounds],
        "finish": sorted({r.finish for _, runs in rounds for r in runs}),
    }


def scenario_prefix(drive, prompts: dict, out: dict) -> None:
    def job(sys_text: str, q: str):
        return [([("system", sys_text), ("user", q)], PREFIX_TOKENS)]

    cold = [drive(job(s, QUESTIONS[0]))[0] for s in prompts["cold"]]
    base = prompts["warm"]
    first = drive(job(base, QUESTIONS[0]))[0]  # populates the cache for `base`
    warm = [drive(job(base, QUESTIONS[1 + i % (len(QUESTIONS) - 1)]))[0] for i in range(PREFIX_WARM)]
    cold_ms = common.median([r.ttft_ms for r in cold])
    warm_ms = common.median([r.ttft_ms for r in warm])
    out["prefix"] = {
        "system_tokens_target": SYSTEM_TARGET_TOKENS, "prompt_tokens": cold[0].tokens_in,
        "cold_ttft_ms_runs": [round(r.ttft_ms, 1) for r in cold], "cold_ttft_ms_median": round(cold_ms, 1),
        "first_request_ttft_ms": round(first.ttft_ms, 1),
        "warm_ttft_ms_runs": [round(r.ttft_ms, 1) for r in warm], "warm_ttft_ms_median": round(warm_ms, 1),
        "warm_tokens_cached": [r.tokens_cached for r in warm],
        "speedup_cold_over_warm": round(cold_ms / warm_ms, 2) if warm_ms else None,
    }


def scenario_short(drive, out: dict) -> None:
    n = 0

    def new_job():
        nonlocal n
        n += 1  # the number comes first, so two prompts share the chat template and nothing after it
        text = f"{n * 37} pages, please. " + STORY.format(topic=TOPICS[n % len(TOPICS)])
        return [("user", text)], SHORT_TOKENS

    drive([new_job()])  # warm-up, discarded
    new, repeat = [], []
    for _ in range(SHORT_PROMPTS):
        job = [new_job()]
        new.append(drive(job)[0])
        repeat.append(drive(job)[0])
    rounds_new, rounds_repeat = [], []
    for _ in range(SHORT_ROUNDS):
        jobs = [new_job() for _ in range(SLOTS)]
        rounds_new.append(drive(jobs))
        rounds_repeat.append(drive(jobs))
    out["short"] = {"prompt_tokens": new[0].tokens_in}
    for name, runs in (("one_new", new), ("one_repeat", repeat)):
        out["short"][f"{name}_ttft_ms_runs"] = [round(r.ttft_ms, 1) for r in runs]
        out["short"][f"{name}_ttft_ms_median"] = round(common.median([r.ttft_ms for r in runs]), 1)
        out["short"][f"{name}_tokens_cached"] = [r.tokens_cached for r in runs]
    for name, rounds in (("conc16_new", rounds_new), ("conc16_repeat", rounds_repeat)):
        per_round = [common.median([r.ttft_ms for r in runs]) for runs in rounds]
        out["short"][f"{name}_ttft_ms_median_per_round"] = [round(m, 1) for m in per_round]
        out["short"][f"{name}_ttft_ms_median"] = round(common.median(per_round), 1)
        out["short"][f"{name}_tokens_cached"] = [sum(r.tokens_cached for r in runs) for runs in rounds]


# --------------------------------------------------------------------------- subjects
def run_scenarios(drive, wanted: set[str], prompts: dict) -> dict:
    out: dict = {}
    if "single" in wanted:
        scenario_single(drive, out)
    if "conc16" in wanted:
        scenario_conc(drive, out)
    if "prefix" in wanted:
        scenario_prefix(drive, prompts, out)
    if "short" in wanted:
        scenario_short(drive, out)
    return out


def subject_engine(model: str, threads: int, ctx: int, wanted: set[str], prompts: dict) -> dict:
    from epigram import _core

    engine = _core.Engine.load(model, n_ctx=ctx, max_seqs=SLOTS, n_threads=threads, n_gpu_layers=-1,
                               embedding=False, prefix_cache=True)
    try:
        return run_scenarios(engine_driver(engine), wanted, prompts)
    finally:
        engine.close()


def subject_epigram_http(model: str, threads: int, ctx: int, wanted: set[str], prompts: dict) -> dict:
    port = common.free_port()
    with tempfile.TemporaryDirectory(prefix="epigram-bench-cmp-") as tmp:
        root = Path(tmp)
        toml = f"""
[models.local]
provider = "local"
path = "{model}"
n_ctx = {ctx}
max_seqs = {SLOTS}
threads = {threads}
gpu_layers = "auto"
prefix_cache = true
price_in_per_mtok = 0
price_out_per_mtok = 0
max_tokens = 1024
"""
        common.write_app(root, toml, "local", client_system=True)  # the prefix scenario sends a system prompt
        env = dict(os.environ, EPIGRAM_ROOT=str(root), EPIGRAM_PROFILE="dev")
        proc = common.popen(
            [sys.executable, "-m", "uvicorn", "--factory", "epigram.app:create_app", "--host", "127.0.0.1",
             "--port", str(port), "--log-level", "warning", "--no-access-log"], env=env)
        try:
            _wait_ready(proc, f"http://127.0.0.1:{port}/readyz", 300)
            key = (root / "data" / "dev-key.txt").read_text(encoding="utf-8").strip()
            return run_scenarios(http_driver("epigram-http", port, key), wanted, prompts)
        finally:
            common.stop(proc, 30)


def subject_llama(model: str, threads: int, ctx: int, wanted: set[str], prompts: dict) -> dict:
    if not SERVER_BIN.exists():
        raise SystemExit(f"{SERVER_BIN} not found: run `make bench-server`")
    port = common.free_port()
    cmd = [str(SERVER_BIN), "-m", model, "--host", "127.0.0.1", "--port", str(port), "-c", str(ctx), "-np", str(SLOTS),
           "-t", str(threads), "-tb", str(threads), "-ngl", "99", "--no-webui", "--alias", "bench"]
    proc = common.popen(cmd)
    try:
        _wait_ready(proc, f"http://127.0.0.1:{port}/health", 300)
        res = run_scenarios(http_driver("llama-server", port, None), wanted, prompts)
        res["server_command"] = " ".join(cmd[:1] + ["-m", "<model>"] + cmd[3:])
        return res
    finally:
        common.stop(proc, 30)


def _wait_ready(proc: subprocess.Popen, url: str, timeout: float) -> None:
    import httpx

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early ({proc.returncode}): {common.log_tail(proc)}")
        try:
            if httpx.get(url, timeout=1.0).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.3)
    raise RuntimeError(f"{url} not ready after {timeout}s")


# --------------------------------------------------------------------------- report
def markdown(res: dict, note: str) -> str:
    subj = res["subjects"]
    names = [n for n in ("epigram-engine", "epigram-http", "llama-server") if n in subj]

    def cell(n, sc, key, fmt="{}"):
        v = subj[n].get(sc, {}).get(key)
        return fmt.format(v) if v is not None else "n/a"

    lines = [f"Results ({note}), model `{res['model']}`, {res['machine'].get('cpu', '')}, threads {res['threads']}", "",
             "| Scenario | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for label, sc, key in (("Single stream decode tok/s (median of 5)", "single", "decode_tps_median"),
                           ("16 concurrent aggregate tok/s (median of 3)", "conc16", "aggregate_tps_median"),
                           ("Prefix cold TTFT ms (median of 3)", "prefix", "cold_ttft_ms_median"),
                           ("Prefix warm TTFT ms (median of 5)", "prefix", "warm_ttft_ms_median"),
                           ("Prefix cold / warm", "prefix", "speedup_cold_over_warm"),
                           ("New short prompt TTFT ms (median of 9)", "short", "one_new_ttft_ms_median"),
                           ("Repeated short prompt TTFT ms (median of 9)", "short", "one_repeat_ttft_ms_median"),
                           ("16 new short prompts TTFT ms (median of 3)", "short", "conc16_new_ttft_ms_median"),
                           ("16 repeated short prompts TTFT ms (median of 3)", "short", "conc16_repeat_ttft_ms_median")):
        lines.append(f"| {label} | " + " | ".join(cell(n, sc, key) for n in names) + " |")
    if "llama-server" in subj:
        lines += ["", "| Target | epigram-engine | epigram-http |", "|---|---|---|"]
        for label, sc, key in (("Single stream >= 95% of llama-server", "single", "decode_tps_median"),
                               ("16 concurrent >= llama-server", "conc16", "aggregate_tps_median")):
            ref = subj["llama-server"].get(sc, {}).get(key)
            row = []
            for n in ("epigram-engine", "epigram-http"):
                v = subj.get(n, {}).get(sc, {}).get(key)
                row.append(f"{v / ref * 100:.1f}% of llama-server" if v and ref else "n/a")
            lines.append(f"| {label} | " + " | ".join(row) + " |")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="single,conc16,prefix,short", help="comma list of scenarios")
    ap.add_argument("--subjects", default="epigram-engine,epigram-http,llama-server")
    ap.add_argument("--note", default=common.NOTE)
    args = ap.parse_args()

    model = os.environ.get("EPIGRAM_BENCH_MODEL")
    if not model or not Path(model).is_file():
        print("compare_llama_server: set EPIGRAM_BENCH_MODEL to a GGUF file; skipping")
        return 0
    if not SERVER_BIN.exists():
        print(f"compare_llama_server: {SERVER_BIN} missing (run `make bench-server`); skipping")
        return 0
    model = str(Path(model).resolve())
    threads = int(os.environ.get("EPIGRAM_BENCH_THREADS", "4"))
    ctx_per_slot = int(os.environ.get("EPIGRAM_BENCH_CTX_PER_SLOT", "2048"))
    ctx = ctx_per_slot * SLOTS
    wanted = set(args.only.split(","))

    from epigram import _core

    sizer = _core.Engine.load(model, n_ctx=4096, max_seqs=1, n_threads=threads, n_gpu_layers=0, embedding=False,
                              prefix_cache=False)
    try:
        prompts = {"warm": system_prompt(sizer, "A"),
                   "cold": [system_prompt(sizer, t) for t in ("B", "C", "D")]}
        prompt_tokens = int(sizer.count_chat_tokens([("system", prompts["warm"]), ("user", QUESTIONS[0])]))
    finally:
        sizer.close()

    res: dict = {"benchmark": "compare_llama_server", "date": common.today(), "note": args.note,
                 "machine": common.machine(), "model": Path(model).name, "threads": threads,
                 "kv": {"total_cells": ctx, "llama_server_slots": SLOTS, "llama_server_ctx_per_slot": ctx_per_slot,
                        "epigram_n_ctx_shared_pool": ctx, "epigram_max_seqs": SLOTS},
                 "system_prompt_tokens": prompt_tokens, "subjects": {}}
    fns = {"epigram-engine": subject_engine, "epigram-http": subject_epigram_http, "llama-server": subject_llama}
    for name in args.subjects.split(","):
        print(f"== {name} ...", flush=True)
        res["subjects"][name] = fns[name](model, threads, ctx, wanted, prompts)
    short = [f"{n}/{sc}: tokens_out {d['tokens_out_runs']}" for n, s in res["subjects"].items()
             for sc, d in s.items() if isinstance(d, dict) and "tokens_out_runs" in d]
    res["early_stop_check"] = short
    path = common.write_json(f"compare-{common.today()}.json", res)
    md = markdown(res, args.note)
    (common.RESULTS_DIR / f"compare-{common.today()}.md").write_text(md + "\n", encoding="utf-8")
    print("\n" + md + "\n\n" + "\n".join(short) + f"\nwrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
