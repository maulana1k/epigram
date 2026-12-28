# Roadmap

epigram is built in milestones M0 to M8; each one ends in a usable release with a measured exit criterion.

> **Note:** v0.1.0 is the first public release. It includes M0, M1, M2, M3, M4, M5, M8 and most of M6 (exact cache, jobs, job webhooks, tools and agent runs), plus the agent kit, the agent companions, `epigram mcp`, the agent benchmark, the secure-by-default policy pack, the risk ledger and performance budgets. Known limitations are listed in `CHANGELOG.md` at the repository root.

## Milestones

| # | Name | What ships | Status |
|---|---|---|---|
| M0 | Conventions | Project layout, file-based routing, dependency injection, profiles, CLI (`new`, `dev`, `generate`, `run`, `test`, `build`, `keys`, `costs`, `logs`, `doctor`), epigram Studio (playground and dashboard) | In v0.1.0 |
| M1 | Gateway core | Hosted adapters, fallback, SSE, keys and scopes, rate limits, budgets, costs, SQLite and event log, basic metrics | In v0.1.0 |
| M2 | Local inference | llama.cpp backend, continuous batching, prefix cache, embeddings, benchmarks against `llama-server` | In v0.1.0 |
| M3 | Guard | PII (including NIK and NPWP) and blocklists, streaming masking, schema output, constrained decoding on the local engine, injection rules, `ctx.untrusted`, link and image checks, an optional safety model | In v0.1.0 |
| M4 | Observe | Traces, full metrics, redacted logs, retention and purge | In v0.1.0 |
| M5 | Improve | Prompt registry, evals with a CI gate, feedback, model versions and canary | In v0.1.0 |
| M6 | Scale work | Exact and semantic cache, RAG, jobs, webhooks, tools and agent loop | Exact cache, jobs, job webhooks, tools and the agent loop in v0.1.0. RAG and the semantic cache are planned next |
| M7 | Adapt | LoRA fine-tuning on the local engine | Planned |
| M8 | Any model | `@predict` typed task API, ONNX Runtime engine with micro-batching, Python model runner, generic AI API adapter, pricing units, media IO | In v0.1.0 |

The agent work came first (decision R2), because epigram is judged by how reliably AI coding agents build correct apps on it (ADR-012): the **agent kit** (diagnostic codes, `--json` on every command, a JSON Schema for `epigram.toml`, OpenAPI, `epigram api`, `epigram check` with project rules), the **agent companions** (`epigram new --agent claude|grok|codex|none`, `epigram agent init|update|status|brief`, `epigram mcp`), the **agent benchmark**, the **secure-by-default policy pack**, the **risk ledger** and **performance budgets**. Then came M4 with the PII scanner and per-tenant BYOK, M8, which makes LLMs, classic ML, deep learning and any AI provider API first-class (ADR-014), M6a, and M3 and M5 (decisions R3 and R4). Tools and agent runs followed (decision A49).

## What is planned

In order, as direction rather than a schedule (decisions A52, A56 and A58):

1. **v0.2:** document search (RAG), with a page that shows which documents match a question and how closely. Then the distribution of model outputs: how classes, scores, answer lengths and stop reasons are spread, and how that changes over time. Also in v0.2:
   - **Streams that survive a lost connection.** A client that drops can come back for the rest of the answer, and stopping is a separate request.
   - **Stuck detector.** It notices output that repeats itself, and an agent that makes the same call with the same result again and again.
   - **Prompt X-ray.** It shows which part of a prompt uses how many tokens, and which line made a cached start useless.
   - **Thinking support for local models.** Thinking is kept apart from the answer and has its own limit.
   - **Services in jobs.** A background job receives services by type hint, as routes and tools do, and `epigram check` reports a wrong job signature.
2. **v0.3:** a history of model versions, with a fingerprint of the model file and a way back to an earlier one. It builds on the [canary](../guides/models-and-fallback.md#canary). Then the semantic cache.
3. **Later:** LoRA fine-tuning on the local engine (M7), with a link from a model to the training run that made it, then 1.0. Plugins (A5) and `epigram upgrade` (A10) come in a later milestone.

Epigram does not track training experiments. A separate tool does that, and epigram runs the model that comes out.

Each milestone is usable on its own.

## Exit criteria

A milestone is done only when its exit criteria are **measured**, not assumed.

| # | Exit criteria |
|---|---|
| M0 | `epigram new` to a running streaming route in under 5 minutes. [Benchmarks](benchmarks.md) measures the server start, not the whole path. Startup errors name the file and parameter for route conflicts, unresolved dependencies and cycles. `epigram doctor` prints the route table. |
| M1 | An example app streams through a fallback chain. Gateway overhead p99 under 2 ms added at 100 concurrent streams with a mock provider. Client disconnect stops the upstream call. Measured numbers: see [Benchmarks](benchmarks.md). |
| M2 | Measured by `bench/compare_llama_server.py` on the same GGUF model and machine: single stream decode at least 95% of `llama-server`; aggregate tokens/s at 16 concurrent streams at least `llama-server`; time to first token for a repeated 1,500-token system prompt at least 3 times faster warm than cold. Findings are recorded even when a target is missed. Measured numbers: see [Benchmarks](benchmarks.md). |
| M3 | 100% recall on the PII test corpus for supported formats. Zero leaked masked spans in streamed output under fuzzed chunk boundaries. Schema-constrained output on the local engine is never invalid. |
| M4 | Every request has a complete trace. No raw PII in logs on the seeded PII test corpus. |
| M5 | Changing a prompt to a worse version fails `epigram eval` in CI. |
| M6 | Cache hit rate and saved cost appear in `epigram costs`. A killed job resumes from its checkpoint. |
| M7 | To be defined in the M7 plan. |
| M8 | Decision ADR-014: `@predict` on ONNX, Python and hosted models works through the full pipeline; micro-batching speedup `onnx_batch_speedup` at least 2.0; per-unit and per-call costs in `epigram costs`; a Studio form for a predict route. |

> **Note:** The agent work is judged by the agent benchmark pass rate (ADR-012).

## How a milestone moves

1. Settle the open decisions it depends on in [Decision Records](decisions.md).
2. Write an implementation plan (see [AI-Assisted Development](ai-assisted-development.md)).
3. Implement in small pull requests, each with tests ([Testing](testing.md)).
4. Measure the exit criteria and record the numbers in the pull request that closes the milestone.
5. Update the docs pages for that milestone and remove their **Planned** callouts.

## Beyond the milestones

epigram is an open-source framework. Services around it may be considered later; nothing is committed. See [Portability and Seams](ecosystem.md).

## Related

- [Decision Records](decisions.md)
- [AI-Assisted Development](ai-assisted-development.md)
- [Architecture overview](../architecture/overview.md)
