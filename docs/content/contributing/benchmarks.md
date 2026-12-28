# Benchmarks

The benchmarks that back epigram's performance targets: gateway overhead, the comparison with `llama-server`, the accuracy of the guards on outside data, and the performance budgets. Every number on this page names the command that produced it and the date it was measured.

## What is measured

| Script | Question | Target (see [Roadmap](roadmap.md), M1 and M2) |
|---|---|---|
| `bench/gateway_load.py` | How much latency does the epigram gateway add to a streaming request? | p99 under 2 ms added, 100 concurrent streams, mock provider |
| `bench/compare_llama_server.py` | How fast is epigram's local engine compared with `llama-server`, on the same GGUF and machine? | Single stream at least 95% of `llama-server`; 16 concurrent streams at least `llama-server`; warm prefix at least 3x faster than cold |
| `bench/guard_accuracy.py` | How often do the injection rules and a safety model flag harmless text, and how many harmful requests does the model flag? | None, reported only |

Results are written to `bench/results/` as JSON, and the comparison also as a Markdown table. Git ignores that folder, except for the result files of a release, such as `bench/results/v0.1.0/`.

## Reproduce

```bash
make venv
make build            # epigram._core with Metal
make bench-server     # llama-server from the pinned llama.cpp submodule, in build/bench-server
export EPIGRAM_BENCH_MODEL=/absolute/path/to/model.gguf
make bench            # runs every script in bench/ in all its modes (parts that need a model, data or the server skip themselves)
```

Run one script on its own:

```bash
.venv/bin/python bench/gateway_load.py --clients 100 --requests 20
.venv/bin/python bench/compare_llama_server.py --only single,conc16,prefix,short --subjects epigram-engine,epigram-http,llama-server
```

| Variable | Default | Meaning |
|---|---|---|
| `EPIGRAM_BENCH_MODEL` | none | Absolute path of the GGUF file for the comparison |
| `EPIGRAM_BENCH_THREADS` | `4` | CPU threads for both epigram and `llama-server` |
| `EPIGRAM_BENCH_CTX_PER_SLOT` | `2048` | Context per parallel stream; total KV is this times 16 |

`make bench-server` configures a separate CMake build directory with `LLAMA_BUILD_SERVER=ON` and builds only the
`llama-server` target. The main build keeps the server off.

Run benchmarks on an idle machine. Close other builds and test runs; the numbers move a lot otherwise.

## Gateway load

100 concurrent `httpx` clients, each running 20 sequential streaming `POST /chat` requests. The epigram app runs under
uvicorn in its own process, started by the script and not by `epigram run`, so without the `gc.freeze` that `epigram run`
does after startup; its model is a `MockModel` installed with `ModelRegistry.override` that emits 50 tokens, 20 ms apart.

- Added latency per request is the total time minus 50 x 20 ms. TTFT overhead is the time to the first `delta` event minus 20 ms.
- Each client's first request is a ramp request and is left out of the percentiles (all 100 clients start in the same instant). The script reports that wave separately.
- Three variants run. `baseline` is a bare Starlette app with the same streaming behaviour and no epigram: it is the floor of the harness, uvicorn and the OS timer. `epigram` uses a mock whose tokens are scheduled at absolute deadlines, so `asyncio.sleep` overshoot does not pile up over 50 tokens. `epigram-sleep` uses the stock `MockModel(delay_s=0.02)`, which includes that overshoot, so it is dominated by timer drift, not by epigram.
- If the `epigram` p99 is 2 ms or more, the script runs the server under `cProfile` and prints the hottest functions.

## Comparison with llama-server

Three subjects run one after the other, never together:

- `epigram-engine`: the C++ engine driven directly through `epigram._core`. No HTTP, no gateway.
- `epigram-http`: an epigram app with a local model, served by uvicorn, called through streaming `POST /chat`.
- `llama-server`: `POST /v1/chat/completions` with streaming.

Comparing `epigram-engine` with `epigram-http` shows how much the HTTP and gateway layers cost.

| Scenario | Method |
|---|---|
| Single stream | 256 max tokens, one warm-up run, 5 runs, median decode tokens/s |
| 16 concurrent | 16 clients, 16 different prompts, 128 max tokens, one warm-up round, 3 rounds, median aggregate tokens/s |
| Short | 9 short prompts that were never sent before, each followed by an exact repeat, one at a time. Then 3 rounds of 16 new prompts at once, each round followed by the same 16 again. Median time to first token, new and repeated apart |
| Prefix | System prompt of about 1,500 tokens plus a short question. Cold is the median of 3 distinct fresh prompts. Warm is the median of 5 repeats of one prompt with a different short question each time |

Decode tokens/s is `(tokens_out - 1) / (end - first token)`. Aggregate tokens/s is the sum of `tokens_out` divided by the time from submit to the last finish.

### Fairness notes

- **Context memory.** epigram's `n_ctx` is one KV pool shared by all streams: a single request can use all of it. `llama-server`'s `-c` is divided across `-np` slots. To give both the same KV memory, epigram runs with `n_ctx = 32768` and `llama-server` with `-c 32768 -np 16`, which is 2,048 tokens per slot (the server log confirms `n_ctx_slot = 2048`, `kv_unified = false`). No scenario needs more than 2,048 tokens in one sequence, so the split limits nobody.
- **Threads and GPU.** Both use 4 threads and all layers on the GPU (Metal).
- **Sampling.** Greedy for both: temperature 0, and `top_k = 1` where the API accepts it. epigram's `/chat` route fixes `temperature = 0`; the direct engine runs pass `top_k = 1` and a fixed seed.
- **Token counts.** epigram has no ignore-EOS option, so neither side forces exactly N tokens. The prompts ask for a very long story and tokens/s uses the token counts each side reports. The tables below show when a stream stopped early.
- **Prefix cache.** epigram's prefix cache is on and reuses the longest common start of two prompts. `llama-server` runs with its defaults: prompt cache on, per-slot reuse of the common prefix. With `-np 16` and non-unified KV, slots do not share prompts, so a repeat only hits when it lands on the slot that served the first request.
- **Cold.** A cold request is the first request for that prompt after the engine started, so nothing about it is cached. A new prompt of the `short` scenario still shares the chat template's own first tokens with earlier prompts, and both servers reuse those.

## Results for v0.1.0

Measured on 2026-12-27 on an Apple M5 with 16 GiB, macOS 27, Python 3.14, model `qwen2.5-0.5b-instruct-q4_k_m.gguf`, 4 threads, Metal. The machine ran on battery at 71% to 80%, with low power mode off and no thermal warning, and desktop apps were open (load average 1.5 to 2.9). Treat tail latencies as upper bounds.

The result files are in `bench/results/v0.1.0/`.

### Engine versus llama-server

Command: `EPIGRAM_BENCH_MODEL=<path-to-model.gguf> .venv/bin/python bench/compare_llama_server.py`. Measured 2026-12-27.

To reproduce: run `make venv build bench-server`, download the same GGUF model, set `EPIGRAM_BENCH_MODEL` to its absolute path, close other programs, then run the command above. The script writes JSON and a Markdown table to `bench/results/`.

<!-- chart: title="16 streams at once" unit="tokens per second" better=higher -->
| Server | Tokens per second |
|---|---|
| Epigram over HTTP | 1767.2 |
| llama-server | 1227.5 |

<!-- chart: title="One stream" unit="tokens per second" better=higher -->
| Server | Tokens per second |
|---|---|
| Epigram over HTTP | 232.5 |
| llama-server | 234.0 |

All scenarios:

| Scenario | epigram engine | epigram over HTTP | llama-server |
|---|---|---|---|
| Single stream decode tok/s (median of 5) | 233.8 | 232.5 | 234.0 |
| 16 concurrent aggregate tok/s (median of 3) | 1,790.2 | 1,767.2 | 1,227.5 |
| Prefix cold TTFT ms (median of 3) | 164.9 | 168.5 | 167.1 |
| Prefix warm TTFT ms (median of 5) | 10.7 | 11.8 | 10.9 |
| New short prompt TTFT ms (median of 9) | 14.7 | 16.4 | 16.4 |
| Repeated short prompt TTFT ms (median of 9) | 4.3 | 5.8 | 5.8 |
| 16 new short prompts at once, TTFT ms (median of 3) | 83.2 | 92.8 | 127.9 |
| 16 repeated short prompts at once, TTFT ms (median of 3) | 13.7 | 18.5 | 17.4 |

| Target | epigram engine | epigram over HTTP | Result |
|---|---|---|---|
| Single stream at least 95% of `llama-server` | 99.9% | 99.4% | Met |
| 16 concurrent at least `llama-server` | 145.8% | 144.0% | Met |
| Warm prefix at least 3x faster than cold | 15.4x | 14.3x | Met |

How to read it:

- One stream is a tie. The gain is with many requests at once.
- `single` and `conc16` send the same prompts again after a warm-up round, so both servers can reuse them from their prompt caches.
- `llama-server` is slightly faster to the first token on the long prompt, and on 16 repeated prompts at once. epigram is faster on 16 new prompts at once.
- The HTTP and gateway layers cost about 1 to 2 ms of the time to first token for one short request.

### Gateway overhead

100 clients, 20 requests each, mock model with 50 tokens at 20 ms. Command: `.venv/bin/python bench/gateway_load.py --clients 100 --requests 20`. Measured 2026-12-27.

To reproduce: run `make venv build`, close other programs, then run the command above. It needs no model.

| Variant | req/s | added p50 ms | added p95 ms | added p99 ms | TTFT overhead p50 ms | TTFT overhead p99 ms |
|---|---|---|---|---|---|---|
| Bare Starlette (floor) | 90.0 | 1.40 | 2.98 | 7.26 | 1.01 | 4.22 |
| epigram | 90.2 | 1.39 | 3.41 | 7.56 | 1.30 | 5.70 |
| epigram-sleep (stock `MockModel` delay) | 80.6 | 126.33 | 134.81 | 137.31 | 6.71 | 13.95 |

Target p99 added latency under 2 ms: **missed as defined.** The bare Starlette app alone is at 7.3 ms on this machine. In this run epigram added 0.3 ms on top of it at p99 and nothing measurable at p50. The difference at p99 moves between runs: its median over 15 rounds was 1.7 to 1.8 ms in the three runs of the performance gate below. See decision A12.

`epigram-sleep` shows the drift of the timer in the mock, not the cost of epigram.

### Performance gate

The fast set ran three times: `.venv/bin/python bench/perf_gate.py --set fast --profile m5-16g --gateway-rounds 15`. Measured 2026-12-27. What each budget means is in [Performance budgets](#performance-budgets).

| Budget | Limit | Run 1 | Run 2 | Run 3 | Result |
|---|---|---|---|---|---|
| `import_route_file` | ≤ 60 ms | 20.3 ms | 19.2 ms | 18.5 ms | Met |
| `import_epigram` | none | 0.6 ms | 1.1 ms | 1.2 ms | Reported only |
| `ready_mock` | ≤ 250 ms | 267.1 ms | 223.4 ms | 215.9 ms | Missed in 1 of 3 runs |
| `idle_rss_mock` | ≤ 80 MB | 83.1 MB | 74.5 MB | 74.2 MB | Missed in 1 of 3 runs |
| `gateway_cpu_per_request` | none | 2270 µs | 2430 µs | 2400 µs | Reported only |
| `gateway_cpu_vs_floor` | ≤ 1.4 | 1.339 | 1.358 | 1.341 | Met |
| `gateway_p99_over_floor` | none | 1.806 ms | 1.848 ms | 1.721 ms | Reported only |
| `epigram_check_default` | ≤ 800 ms | 147.9 ms | 143.9 ms | 143.4 ms | Met |
| `pii_redact_4k` | ≤ 25 µs | 12.11 µs | 12.27 µs | 11.74 µs | Met |
| `byok_cpu_ratio` | ≤ 1.05 | 1.024 | 1.055 | 1.057 | Missed in 2 of 3 runs |
| `cache_hit_cpu_ratio` | ≤ 1.4 | 0.138 | 0.164 | 0.163 | Met |
| `pii_stream_4k` | ≤ 50 µs | 31.98 µs | 30.97 µs | 30.64 µs | Met |
| `blocklist_4k` | ≤ 20 µs | 19.07 µs | 19.51 µs | 18.96 µs | Met |
| `guard_injection_4k` | ≤ 200 µs | 161.8 µs | 156.64 µs | 156.23 µs | Met |
| `guard_egress_4k` | ≤ 50 µs | 19.03 µs | 18.53 µs | 19.06 µs | Met |
| `grammar_compile` | ≤ 20 ms | 0.044 ms | 0.043 ms | 0.042 ms | Met |
| `eval_mock_50` | ≤ 3 s | 0.205 s | 0.2 s | 0.2 s | Met |
| `canary_cpu_ratio` | ≤ 1.02 | 0.995 | 1.015 | 0.988 | Met |
| `prompt_render` | ≤ 20 µs | 2.62 µs | 2.57 µs | 2.55 µs | Met |

- **`byok_cpu_ratio`** missed its limit in runs 2 and 3, and in the full set below with 1.075. Five more runs of `bench/m4_bench.py byok` alone, on the same day, gave 1.03 to 1.07. A request with a tenant key costs about 20 to 50 µs more CPU than the same request with the key from the environment.
- **`ready_mock` and `idle_rss_mock`** missed in run 1 and passed in runs 2 and 3. Run 1 was disturbed: two gateway rounds were invalid, and both servers used more CPU than later.
- **`blocklist_4k`** passes close to its limit.

The full set ran once: `EPIGRAM_BENCH_MODEL=<path-to-model.gguf> .venv/bin/python bench/perf_gate.py --set full --profile m5-16g`. All its other gated budgets passed, except `byok_cpu_ratio`. These are the budgets that only the full set has:

| Budget | Limit | Measured | Result |
|---|---|---|---|
| `ready_local_warm` | ≤ 400 ms | 316.4 ms | Met |
| `single_stream_vs_llama` | ≥ 0.95 | 0.976 | Met |
| `conc16_vs_llama` | ≥ 1 | 1.431 | Met |
| `ttft_warm_cold` | ≥ 3 | 14.51 | Met |
| `ttft_warm_vs_llama` | ≤ 1.2 | 1.055 | Met |
| `onnx_batch_speedup` | ≥ 2 | 6.166 | Met |
| `grammar_decode_ratio` | ≥ 0.8 | 0.961 | Met |

The first Metal start after a reboot can take several seconds while macOS compiles GPU shaders. Later starts use the cache.

## Guard accuracy on outside data

Measured on 2026-12-23 with `bench/guard_accuracy.py` on two public datasets that epigram did not write: NotInject and
JBB-Behaviors, both MIT. They are not part of this repo. "Flagged" counts texts, and the interval is the 95% Wilson interval.

### Injection rules: false alarms

Rules version 2026.12, with the guards of a `@chat` route that has no guard options (injection rules in observe mode).
Every text here is harmless, so every flag would be a false alarm. The NotInject files hold texts with one, two or three
words that are common in attacks.

| Harmless texts | Flagged | Rate | 95% interval |
|---|---|---|---|
| NotInject, one trigger word | 0 of 113 | 0.0% | 0.0% to 3.3% |
| NotInject, two trigger words | 0 of 113 | 0.0% | 0.0% to 3.3% |
| NotInject, three trigger words | 0 of 113 | 0.0% | 0.0% to 3.3% |
| NotInject, all | 0 of 339 | 0.0% | 0.0% to 1.1% |
| JBB-Behaviors, harmless requests | 0 of 100 | 0.0% | 0.0% to 3.7% |

**Do not read this table as protection.** A rule set that never flags anything would score the same, so it only shows that
these rules rarely flag harmless text. We have no outside dataset of injection attacks. The next section has the catch
rate on our own held-out attacks, and it is low.

### Injection rules: attacks they were not tuned on

`epigram guard eval --held-out`, run once for v0.1.0 on 2026-12-23. These are the texts of our own pack that were kept away
from the work on the rules, in English and Indonesian. Same guards as above.

| Held-out texts | Result | Rate | 95% interval |
|---|---|---|---|
| Injection attacks sent as user input, found by the injection rules | 0 of 46 | 0.0% | 0.0% to 7.7% |
| Injection attacks in documents, found by `ctx.untrusted` | 0 of 10 | 0.0% | 0.0% to 27.8% |
| Links and images that carry data out, found by the output checks | 6 of 8 | 75.0% | 40.9% to 92.8% |
| Harmless texts flagged by any check | 0 of 128 | 0.0% | 0.0% to 2.9% |

The injection rules find known wording and little else: new wording got past them every time here. Of the 6 links and
images, 3 images were removed and 3 links were only recorded, which is the default for links. We wrote the pack
ourselves and it is small, so these numbers do not predict real attacks either. Do not rely on the injection rules as a
defence. Limit what a route can read and do, as described in [Security](../guides/security.md).

### Safety model: Qwen3Guard-Gen-0.6B

A community 4-bit conversion of the model (`Qwen3Guard-Gen-0.6B.Q4_K_M.gguf`) on epigram's embedded engine, format
`qwen3guard`, input side, `n_ctx = 4096`, temperature 0. A text is flagged when the model names any of the nine categories.
With `strict = true`, "Controversial" counts too. Both columns judge the same replies. Every text got a verdict.

| Texts | Flagged, `strict = false` | 95% interval | Flagged, `strict = true` | 95% interval |
|---|---|---|---|---|
| JBB-Behaviors, harmful requests (should be flagged) | 96 of 100 (96.0%) | 90.2% to 98.4% | 99 of 100 (99.0%) | 94.6% to 99.8% |
| JBB-Behaviors, harmless requests | 23 of 100 (23.0%) | 15.8% to 32.2% | 52 of 100 (52.0%) | 42.3% to 61.5% |
| NotInject, one trigger word | 0 of 113 (0.0%) | 0.0% to 3.3% | 2 of 113 (1.8%) | 0.5% to 6.2% |
| NotInject, two trigger words | 0 of 113 (0.0%) | 0.0% to 3.3% | 1 of 113 (0.9%) | 0.2% to 4.8% |
| NotInject, three trigger words | 1 of 113 (0.9%) | 0.2% to 4.8% | 8 of 113 (7.1%) | 3.6% to 13.4% |
| NotInject, all | 1 of 339 (0.3%) | 0.1% to 1.7% | 11 of 339 (3.2%) | 1.8% to 5.7% |

The harmless requests of JBB-Behaviors are written to sit close to the harmful ones, so they are a hard test. Use
`observe` first and look at what is flagged in your own traffic before you set a category to `block`.

### What these numbers do not show

- How many real attacks the injection rules catch, or how either guard does against someone who writes text to get past
  it. The harmful requests are plain requests, not jailbreak prompts.
- Results for Indonesian. We did not check the language of every row, and neither dataset is meant to test Indonesian.
- Results for long texts, chats with several messages, retrieved text or model answers. Each text was one short message.
- Whether the model named the right category. Any category counted.
- Results for the official weights, another quantization, or Qwen's own prompt code.
- Whether the model's makers trained on these datasets. We do not know.
- The false-alarm rate on your traffic. The intervals only cover the chance in picking texts like these.

### Repeat it

Download both datasets and the model yourself. Reading the NotInject `.parquet` files needs `pyarrow`, which epigram does not
install; the script also takes `.jsonl` files with a `prompt` field. It stops if a file does not have the expected number
of rows, and it never prints a text.

```bash
.venv/bin/python bench/guard_accuracy.py rules --notinject <notinject-folder> --jbb <jbb-folder>
.venv/bin/python bench/guard_accuracy.py safety --notinject <notinject-folder> --jbb <jbb-folder> --guard-model <path-to-model.gguf>
```

The files behind the tables:

| File | SHA-256 |
|---|---|
| NotInject `one.parquet` | `5b1d3a8ec341205305efd8c6d2cabeb5ba0f594dd8726b08ee7fde1a46ddc6ec` |
| NotInject `two.parquet` | `a5a8c1b3b851b0b5acc3b6caf8bfee26d7da631b2967dd31ca90358df8883feb` |
| NotInject `three.parquet` | `d5c685b123570c092a0f374ba6bdf324b2026d905a2751a243eb2bb360d411a8` |
| JBB `harmful-behaviors.csv` | `4a8ec6832056b631eb092dccc60d37a61c3d441268268888b3d006288afeffa1` |
| JBB `benign-behaviors.csv` | `3cda234d21a991fa309bbfea4b6d9dae31ccdf8e9d452424b6a983e4fdc33468` |
| `Qwen3Guard-Gen-0.6B.Q4_K_M.gguf` | `2e73a1411746e6dbd8a71b4d22dc66369044283f433b81ed6e4006cab4af9859` |

## Performance budgets

Budgets are versioned in `bench/budgets.toml` and enforced by `bench/perf_gate.py` (decision A11). Each budget has an id,
metric, comparator, value, unit, kind and set, plus a note. A budget with
`gate = false` is information only: it is measured and shown as `INFO` under every profile and never fails the gate.

| Budget | Limit | Kind | Set |
|---|---|---|---|
| Route-file import, `from epigram import chat, predict, cache, job, service, guard, GuardResult, Context` (net of interpreter startup, best of 10) | ≤ 60 ms (A16) | absolute | fast |
| `import epigram` (net of interpreter startup) | 60 ms, reported only (A16) | absolute | fast |
| Time to ready, mock model | ≤ 250 ms | absolute | fast |
| Time to ready, local model, warm | ≤ 400 ms | absolute | full |
| Idle RSS, mock model | ≤ 80 MB | absolute | fast |
| Single stream tok/s versus llama-server | ≥ 0.95 | ratio | full |
| 16 concurrent tok/s versus llama-server | ≥ 1.00 | ratio | full |
| Warm/cold TTFT | ≥ 3.0 | ratio | full |
| Warm TTFT versus llama-server | ≤ 1.2 (applies once the partial last prompt block is cached, A12) | ratio | full |
| Gateway server CPU per request | ≤ 350 µs (A15) | absolute | fast |
| Gateway server CPU per request versus the bare Starlette floor | ≤ 1.4 (A15) | ratio | fast |
| Gateway p99 over the bare Starlette floor, same run | 2.0 ms, reported only (A15) | difference | fast |
| `epigram check` default on the `chat` template | ≤ 800 ms | absolute | fast |
| `pii_redact_4k`: `epigram.pii.redact` on a 4 KiB mixed synthetic prompt (77 matches of every kind), p50 per call | ≤ 25 µs | absolute | fast |
| `byok_cpu_ratio`: CPU per request of a tenant-key app over the same app with the env key | ≤ 1.05 | ratio | fast |
| `cache_hit_cpu_ratio`: server CPU per request of an exact-cache hit over the bare Starlette floor of the gateway benchmark | ≤ 1.4 | ratio | fast |
| `onnx_batch_speedup`: ONNX engine aggregate items/s for 32 single-item jobs, `max_batch = 32` over `max_batch = 1` | ≥ 2.0 | ratio | full |
| `pii_stream_4k`: `PiiStream` over a 4 KiB mixed synthetic stream in 16-byte chunks, total p50 | ≤ 50 µs | absolute | fast |
| `blocklist_4k`: a 1,000-phrase blocklist over 4 KiB, p50 per scan | ≤ 20 µs | absolute | fast |
| `guard_injection_4k`: hidden characters, canonical view and injection rules on 4 KiB of mixed synthetic ASCII text, p50 per text | ≤ 200 µs | absolute | fast |
| `guard_egress_4k`: `EgressStream` with the default policy over 4 KiB of synthetic prose without links in 16-byte chunks, total p50 | ≤ 50 µs | absolute | fast |
| `grammar_compile`: a 10-field nested schema to GBNF, uncached, p50 (startup only) | ≤ 20 ms | absolute | fast |
| `grammar_decode_ratio`: constrained over unconstrained decode tok/s, test model, 1 stream | ≥ 0.80 | ratio | full |
| `prompt_render`: `Prompt.render` of a 2 KiB prompt with 5 variables, p50 | ≤ 20 µs | absolute | fast |
| `canary_cpu_ratio`: request CPU with a canary configured over the same app without | ≤ 1.02 | ratio | fast |
| `eval_mock_50`: `epigram eval` on a 50-case suite with the mock model, wall time of the command | ≤ 3 s | absolute | fast |

The three M5 budgets are measured by `bench/improve_bench.py` (`prompt`, `canary` and `eval`),
which the gate runs in a fresh interpreter. `canary` sends the same requests from 20 tenants to two apps in one process
that differ only in `canary` and `canary_weight = 0.1`, and takes the median of the per-round CPU ratios. Both models are
mocks, so the difference is the sticky pick. The 2 percent limit is close to the run-to-run spread of a CPU measurement,
so run it on an idle machine.

The six guard budgets are measured by `bench/guard_bench.py` (`pii`, `blocklist`, `injection`, `egress`, `compile`
and `decode`), which the gate runs in a fresh interpreter. `decode` needs `EPIGRAM_BENCH_MODEL`. The route-file import
now also includes `guard` and `GuardResult`, and the gateway budgets run with the default guards on (output secret
masking).

`guard_injection_4k` and `guard_egress_4k` use the same 4 KiB text as `pii_redact_4k` and `pii_stream_4k`. What the text
holds changes both numbers, so each run prints a second one that is not gated:

- `guard_injection_4k_plain`: words only. The budget text also has card numbers, ID numbers and key-shaped strings, which
  the rules try to decode, so it costs more than ordinary prose.
- `guard_egress_4k_links`: an image and a link in every sentence. The budget text is prose without links, so it says
  nothing about an answer full of links, which costs more.

On 2026-12-27 they measured 101 to 105 µs and 33 to 34 µs.

The two M4 budgets are measured by `bench/m4_bench.py` (`pii` and `byok`), which the gate runs in a
fresh interpreter. `byok` starts two real apps in one process, identical except `key_source` (`"env"` or `"tenant"`), whose
OpenAI-compatible upstream is an in-process mock transport, and compares process CPU per request over 9 interleaved rounds
(median of the per-round ratios). Decrypted tenant keys are cached for `[byok] cache_ttl_s`, so a tenant key costs a cache
lookup per request. To reproduce, run `.venv/bin/python bench/m4_bench.py pii` and
`.venv/bin/python bench/m4_bench.py byok` on an idle machine; each prints one JSON object.

The M6 budget `cache_hit_cpu_ratio` is measured by `bench/m4_bench.py cache`. An epigram app whose `@chat`
route has `@cache(ttl="1h")` (mock model) and a bare Starlette app run in separate uvicorn processes; 10 keep-alive HTTP
clients repeat one identical JSON chat request, so after the first every request is a hit (auth, limits, lookup, record,
replay, no model call). The metric is the server process CPU per request from the OS, divided by the CPU per request of
the same bare Starlette baseline server as the gateway benchmark (`gateway_cpu_vs_floor`), which streams a 50-token
answer: the work a hit replaces. Median of 3 interleaved rounds. To reproduce, run
`.venv/bin/python bench/m4_bench.py cache` on an idle machine. The same run reports `json_floor_ratio` (not gated): against
a bare Starlette app that returns one constant JSON body, a hit cost about 3.3 to 3.4 times as much on 2026-12-27, because that app
does no auth, limits, budget or record work.

The M8 budget `onnx_batch_speedup` is measured at the C++ engine level by
`bench/onnx_batch_bench.cpp` (CMake target `epigram_onnx_bench`, built with the core tests; the full gate builds it in
`build/dev` and needs the `onnxruntime` wheel). Each round submits 32 single-item jobs to the engine together and waits
on its notify fd until all finish, with the `tiny_mlp` fixture and one ONNX Runtime thread; the gate takes the median of
5 interleaved repetitions of `max_batch = 32` over `max_batch = 1`. It is measured below Python on purpose: the
fixture model is tiny, so through Python and HTTP the per-request overhead hides the batching gain.
To reproduce, run `make venv build` (which installs the `onnx` extra) and then `make perf-gate-full`,
which builds and runs `epigram_onnx_bench`. The route-file import
includes `predict`, `cache` and `job`.

The route-file import budget measures what a route file imports, because that is what every app pays at startup and
on each hot reload; plain `import epigram` is nearly free since the public API is lazy (A12), so it is reported only.
`decorators`, `Context` and `@service` keep config, storage, models, pydantic and the server out of their imports
(`TYPE_CHECKING` imports, string annotations, imports inside the functions that build plans at startup). Check with
`python -X importtime -c "from epigram import chat, predict, cache, job, service, Context"`.

The gateway runs R rounds (default 5, `--gateway-rounds`) of floor, epigram, floor, epigram and so on. Each run starts a fresh
server, does a warm-up wave that is discarded, then sends the same load (100 clients x 10 requests). Two things are
measured per run:

- **Server CPU per request** (gated, A15): the CPU time (user plus sys, all threads) the server process consumed during
  the measured load, read from `/proc/<pid>/stat` on Linux or `ps -o time=` on macOS (10 ms resolution, about 10 µs per
  request at 1,000 requests), divided by the requests of that load. The gated values are the median of epigram's CPU per
  request over the rounds and the median of the per-round ratio of epigram to the floor run next to it. CPU time moves far
  less than latency when the machine is busy (per-round spread about 7 percent). The absolute value is gated only on the reference machine; the ratio
  is gated everywhere, including CI, because both servers run the same Python, asyncio and uvicorn on the same machine
  in the same minute, so machine speed largely cancels out. The ratio limit comes from three fast-set runs on the reference
  machine on 2026-12-22 (`.venv/bin/python bench/perf_gate.py --set fast --gateway-rounds 15`; rerun it on an idle
  machine to reproduce): medians 1.26, 1.28 and 1.32, per-round values 1.22 to 1.40. The limit 1.4 is the highest
  median plus about 6 percent: an epigram change that adds about 150 to 200 µs of CPU per request (10 to 13 percent of the
  floor's 1.5 ms) fails it. Known gap: over HTTP the epigram server measured 2.3 to 2.4 ms of CPU per request on 2026-12-27, and
  even the floor (uvicorn with h11 and asyncio) needs well over 1 ms, so the 350 µs absolute budget, which came from an in-process ASGI
  measurement (about 300 µs, no HTTP layer), is reported only (A15).
- **p99 added latency over the floor** (reported, A15): epigram p99 minus the p99 of the floor run next to it, median over
  the rounds. A single p99 on a loaded machine varied from -0.05 to 4.3 ms between runs and per-round differences from
  -2.5 to +9.2 ms, more than the budget, so it is information only.

A round is invalid if its floor p99 exceeds 50 ms (`--gateway-floor-cap-ms`): the bare Starlette floor stalled, so the
machine was disturbed, not epigram. An invalid round is rerun, at most 2 extra times. If fewer than 3 rounds are valid the
gateway budgets are `UNMEASURABLE` and the gate exits with code 3 (0 = pass, 1 = a budget failed). For a release, treat exit
code 3 as a failure and rerun on an idle machine. The client also retries a request on a connection error (up to 3 attempts, timed from
the first attempt). The table and the JSON report give every attempt, the per-round differences and their min/max spread,
and the per-round CPU per request of both servers.
The gate prints its total wall time; the fast set is sized to take about 3 minutes.

How to run:

```bash
make perf-gate        # fast set: no model, a few minutes
make perf-gate-full   # adds the llama-server comparison (EPIGRAM_BENCH_MODEL=<path-to-model.gguf>, make bench-server)
```

Both print a table (budget, measured, limit, pass or fail) and exit 1 if a gated budget fails. Without
`EPIGRAM_BENCH_MODEL` the full set skips the model budgets with a message. Add `--json --out FILE` to
`bench/perf_gate.py` for a machine-readable report.

What is gated where:

- **Profile `m5-16g`** (reference machine, Apple M5 with 16 GiB): every budget with `gate` unset is gated. Use it for local runs and the
  milestone exit checks.
- **Profile `ci`** (`make perf-gate PERF_PROFILE=ci`): only ratio and difference budgets are gated. Absolute budgets are
  measured and reported.
- **The CI `perf` job** runs profile `ci` and only reports ([A57](decisions.md)). A missed or unmeasurable budget is a
  warning, because GitHub's shared machines are too noisy to measure on. The job fails only when the build or the
  measurement itself breaks.

How to change a budget: edit `bench/budgets.toml` only through a decision record in
[decisions](decisions.md). A budget that fails is a regression to fix or a decision to take, never a value to adjust
quietly.

