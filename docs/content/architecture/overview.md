# Overview

epigram is one process with a Python interface and a C++20 core, built so a small team can ship it as a single container.

> **Note:** This describes v0.1.0. The semantic cache and RAG are planned (see [Roadmap](../contributing/roadmap.md)).

## Goals that shape the design

These are goals, not results. [Benchmarks](../contributing/benchmarks.md) lists what was measured.

1. A production-safe streaming AI endpoint in one route file, from `epigram new` to running in under 5 minutes.
2. Every request is authenticated, rate-limited, budgeted and logged by default (model output is guarded by default too).
3. Small gateway overhead: target p99 added latency under 2 ms, excluding the model.
4. Local inference at least as fast as llama.cpp's `llama-server` on the same model and machine, and faster under concurrency and repeated prompts.
5. The same API for hosted and local models.
6. Portable apps: one build output that runs on a laptop or any container host.

Not goals for now:

- custom inference kernels;
- multi-node clustering inside the framework. Scale by running more instances;
- a full training framework (only LoRA adapters in M7).

## Diagram

```text
                +------------------------------ epigram process ------------------------------+
 HTTP / SSE --->|  Starlette app (built by epigram from app/ conventions)                       |
                |   file-based routes - DI container - request pipeline - handlers (user code)|
                |        |                                                                    |
                |        v                                                                    |
                |  epigram runtime (Python): auth, limits, budgets, router/fallback, costs    |
                |        | nanobind (GIL released)               | async HTTP                 |
                |        v                                       v                            |
                |  epigram-core (C++20)                    hosted adapters (Python)           |
                |   ratelimit tokcount ring notifier       OpenAI-compatible, Anthropic       |
                |   evlog crc32c pii blocklist egress                                         |
                |   engine: scheduler, prefix cache, sampler, llama.cpp backend (GGUF)        |
                |        |                                                                    |
                |        v                                                                    |
                |  storage interfaces -> local: SQLite + event log files                      |
                +-----------------------------------------------------------------------------+
```

nanobind exposes the C++ code to Python as the module `epigram._core`. The GIL (global interpreter lock) is the Python lock that lets only one thread run Python code at a time.

## Python vs C++ split rule

Code goes in C++ when all three hold:

1. It runs per request or per token on the hot path.
2. It is CPU-bound, not waiting on I/O.
3. Its interface can be expressed with plain types.

Everything else stays in Python: HTTP, provider calls (I/O-bound), configuration, storage and orchestration.

Why so little C++:

- Native code is fast, but a bug in the request path can crash the server.
- A small surface is testable and fuzzable (fuzzing feeds random input to find crashes).
- Provider calls wait on the network, so C++ would give no speed gain there.

## Concurrency model

- One process with one asyncio event loop for HTTP and provider I/O.
- The inference engine owns its threads: one scheduler thread per model plus llama.cpp's compute threads.
- **C++ never calls Python.** A callback from a C++ thread would need the GIL and could deadlock or stall the loop.
- Long C++ calls (model load, embedding batches) release the GIL.

Tokens go from the engine to Python in one direction:

1. The engine writes tokens into a lock-free ring, one per stream.
2. It signals through a self-pipe, one per engine.
3. Python has registered the pipe's read end with `loop.add_reader`. It drains the ready list and wakes the matching streams.

There is no polling and no per-token Python work on engine threads. See [Inference Engine](inference-engine.md).

## Module map

| Layer | Module | Language | Role |
|---|---|---|---|
| Conventions | File routes, DI container, profiles, CLI | Python | Builds the app from `app/` |
| HTTP | Starlette app served by uvicorn | Python | Routes and the request pipeline |
| Orchestration | epigram runtime | Python | Auth, limits, budgets, routing, costs |
| Providers | adapters | Python | OpenAI-compatible, Anthropic, the scripted mock, normalized to `Delta` |
| Core | `ratelimit`, `tokcount` | C++ | Token buckets, token estimates |
| Core | `ring`, `notifier` | C++ | Stream rings and event-loop wakeups |
| Core | `evlog`, `crc32c` | C++ | The event log |
| Core | `pii`, `blocklist`, `egress` | C++ | Scanners for the guards and the logs |
| Core | `engine` | C++ | Local inference on llama.cpp |
| Storage | SQLite and event log files | both | Metadata and request records, behind interfaces |
| Dev tools | epigram Studio at `/_epigram` | Python | Local dashboard, dev profile only |

Details: [epigram-core (C++)](epigram-core.md), [Inference Engine](inference-engine.md), [Storage and Data](storage-and-data.md), [Request Lifecycle](request-lifecycle.md).

## Portability seams

Storage, shared state, config, health and model weights are kept behind interfaces or conventions (seams C1 to C7) so apps can move between hosts unchanged. See [Portability and Seams](../contributing/ecosystem.md).

## Ports epigram provides

epigram is built the way it asks apps to be (see [Hexagonal Layout](../guides/architecture-hexagonal.md)). These `typing.Protocol` interfaces are its ports. An app never wraps them in its own.

| Port | Module | Adapters today | What it covers |
|---|---|---|---|
| `Model` | `epigram.models.base` | OpenAI-compatible, Anthropic, mock, local GGUF, ONNX, Python, HTTP | `ctx.model`, `ctx.models[...]` |
| `SecretStore` | `epigram.byok` | SQLite (encrypted tenant keys) | Per-tenant provider keys |
| `CacheStore` | `epigram.runtime.cache` | SQLite | The exact cache |
| `JobStore` | `epigram.jobs` | SQLite | Background jobs and checkpoints |
| `MetadataStore`, `EventSink` | `epigram.storage.base` | SQLite, event log files | Keys, usage, request records (seam C2) |
| `FeedbackStore` | `epigram.feedback` | SQLite | Feedback on requests |

The other seams (C1, C3 to C7) are conventions rather than interfaces: see [Portability and Seams](../contributing/ecosystem.md).

## Known limits

- Single node per instance: rate limits and budgets are per process, so replicas multiply them.
- Token estimates before a call can differ from billed usage, so spend can pass a budget by the error of the estimates of the calls in progress. See [Security](../guides/security.md#rate-limits-and-budgets).
- Guards detect known patterns and cannot guarantee safe output.
