# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). Before 1.0, minor versions may change public APIs.

## [0.1.1] - 2026-12-28

A security fix for the workflow file of new projects, and fixes for `epigram check`.

### Security

- The GitHub Actions workflow of new projects installs epigram from its GitHub release only. Before, pip also looked for
  the name on the package index, where it does not belong to this project. In a project you already have, copy the
  install step from a new project.

### Changed

- The workflow of new projects also runs `epigram check --full --profile prod`, which includes the tests. It ran only the
  evals before.
- `[check]` can no longer turn off F601 (a failing test) or change its severity. Such an entry has no effect, and F802
  says so.

### Fixed

- F502 no longer reports lower-case words under a name such as `CACHE_KEY` or `token_type` as a secret. Names that say
  credential, such as `api_key`, `secret` and `password`, are checked as before.

## [0.1.0] - 2026-12-28

The first public release. It contains milestones M0, M1, M2, M3, M4, M5, M8 and most of M6 of the
[roadmap](docs/content/contributing/roadmap.md): the exact cache, jobs, webhooks, tools and agent runs.

### Added

**Conventions (M0)**

- File-based routing: a file under `app/routes/` is an endpoint, the function name is the HTTP method, and
  `[param].py` captures a path parameter.
- `@service` dependency injection by type hint, with singleton and request scopes. Startup errors name the file and
  parameter for route conflicts, unresolved dependencies and cycles.
- Config profiles in `epigram.toml` with environment overrides; unknown keys are errors.
- A CLI: `new`, `dev`, `run`, `generate`, `test`, `build`, `keys`, `costs`, `logs`, `doctor` and more
  (`epigram --help` lists them all). `epigram new` starts on a mock model, so a new project runs without API keys.
- `epigram console`: a Python prompt with the app running, top-level `await`, `reload()`, and `-c` for scripts.
- Studio, a dev-profile web UI at `/_epigram` with fifteen pages: Overview, Logs, Agent runs, Playground, Routes,
  Prompts, Evals, Jobs, Webhooks, Database, Cache, Config, Models, Keys and Usage. Logs shows what one request did step
  by step, and the exceptions of your code with the line that raised them. A request can be sent again, kept as an eval
  case or copied for a coding agent. Agent runs takes the decisions that a run waits for. Evals runs a suite and shows
  the answers of two versions side by side. Jobs says why a job failed and starts, repeats or cancels one. Webhooks
  says which calls arrived and why one did not. Database shows the tables of epigram, read-only and without secrets.
  Cache shows the hit rate, why requests missed and what is stored. Config shows the settings in force and where each
  one comes from.
- In the dev profile only, epigram records the final prompt of every model call, errors with their stack, log lines and the
  reason of cache misses in `epigram-data/dev-recorder.db`, linked to the request, agent run or job. The file follows
  `log_prompts`, hides secrets, keeps at most 7 days and 64 MiB, and can be deleted at any time. `epigram purge` deletes it.
- `epigram build` writes a manifest and a Dockerfile to `.epigram/output/`.
- `epigram deploy` puts an app on your own Linux server over SSH, with Docker: it tries the new version beside the old one,
  switches, and goes back when the new one is not ready. `--rollback`, `--dry-run`, `deploy status` and `deploy env`.
- `requirements.txt` in the project root is installed in the image, together with epigram. Lines that cannot work there, and
  any login, are refused before the build; a private index works through `PIP_CONFIG_FILE` and a build secret. `epigram check`
  warns about an import that the image will not have (F520).

**Model gateway and cost control (M1)**

- One API for hosted providers (OpenAI-compatible and Anthropic adapters) and local models.
- Fallback chains, used only before the first token and only on retryable errors.
- Server-sent event streaming. A client disconnect stops the upstream call.
- API keys with scopes, token-based rate limits, daily and monthly budgets, and cost per key and per tenant. Prices
  are set by you in config; no price table is shipped.
- Every model call of a handler reserves its worst case before it runs and is charged after it, also when it is
  cancelled or its answer is not used. The reservation counts the `system` text and everything else that is sent.
- SQLite storage with a crash-safe event log, plus `/healthz`, `/readyz` and `/metrics`. Requests do not wait while the event
  log is synced to disk.
- `epigram run` and `epigram dev` take what startup loaded out of Python's garbage collection, so a collection under load does
  not hold up requests. Apps that run inside another program or a test are not affected.
- `epigram run` loads `httpx` at startup only when a hosted model is configured, and the other CLI commands only when they are
  needed.

**Local inference (M2)**

- A C++20 core with an embedded llama.cpp engine (Metal on Apple silicon), continuous batching and a tenant-scoped
  prefix cache. Set `provider = "local"` on a model to use a GGUF file. The cache holds up to 32 prompts per model,
  short ones included, and gives way to running requests one prompt at a time when the KV pool is full.

**Agent kit**

- Stable diagnostic codes with hints and docs links, and `--json` output on every command.
- A JSON Schema for `epigram.toml`, `epigram api` (the public API manifest), `epigram routes` and `epigram openapi`.
- `epigram check`: config, discovery, API usage, project rules, policy, evals, and with `--full` types and tests.
- `epigram mcp`, an MCP server for AI coding agents, and `epigram agent init|update|status|brief`.
- Agent kits for Claude Code, Grok Build and Codex, each with the same 13 skills, 2 helper agents and 3 hooks. `epigram new`
  and `epigram agent init` detect the agent that runs them.
- `epigram agent brief`: the errors, models, jobs and routes of the project, given to the agent when a session starts.
- An agent benchmark with 24 tasks (`make bench-agent`).

**Guardrails (M3)**

- A streaming PII scanner in the C++ core for email, phone, card, NIK, NPWP, IBAN and secrets, with typed
  placeholders and a hold-back that does not delay the first token.
- Blocklists (whole words, ASCII case-insensitive).
- A guard API (`guard`, `guard.input`, `guard.output`, `guard.custom`) wired into the request pipeline.
- Schema output: JSON Schema compiled to a grammar for constrained sampling on the local engine, and provider
  structured output for hosted models, with schema retries.
- Injection rules: known English and Indonesian wording that tries to replace a model's instructions. Recorded by
  default, blocked with `injection = "block"`.
- `ctx.untrusted` wraps documents, web pages, emails and tool results: it removes hidden characters, labels the text as
  data and checks each item. `[guard] untrusted` observes, drops or blocks an item with a hit.
- Links and images in answers: the address of an image is removed unless its host is in `link_hosts`; links are
  counted, and can be removed or blocked. It works on streams.
- Style sheets in answers: with `images = "strip"` (the default) the content of `<style>` elements is removed, and a
  `style` attribute with `image-set`, `var(` or `--` in it is emptied. Set `images = "observe"` for a route that answers
  with HTML or CSS.
- Hidden characters are removed from the input, and control characters and terminal escape sequences from the answer.
- `guard.output(leak=...)` finds 12 or more consecutive words of the system prompt in an answer.
- An optional safety model (`[guard.classifier]` and `moderation`): a local Qwen3Guard model, a hosted moderation
  endpoint, or your own model. When it cannot check a text that it may block, the request ends with 503
  `guard_unavailable`.
- Observe mode (`mode = "observe"`) records what guards would block and blocks nothing.
- An audit entry per check in the request record, without the text that matched, and guard metrics.
- `epigram guard test`, `epigram guard eval` and `epigram generate guard`.

**Observability (M4)**

- A trace in every request record (W3C trace ids, incoming `traceparent`), full metrics, and optional OTLP/HTTP
  export.
- Exported traces carry token counts (`gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`) and cost
  (`epigram.cost_usd`) per model call. The `gen_ai` names are still in development in OpenTelemetry and may change in a
  later release.
- `epigram traces`, `epigram pii` and offline `epigram purge --tenant`.

**Quality (M5)**

- A prompt registry with versioned prompt files (`prompts/<name>.v<N>.md`) and `epigram prompts list|show|diff`.
- `epigram eval` with TOML suites, scorers, a baseline gate for CI and a cost cap. New projects include a CI workflow
  that runs the eval gate.
- Feedback (`POST /feedback/{request_id}`, `epigram feedback stats`, `epigram export feedback`).
- Model canaries, sticky per tenant, with `epigram canary status`.

**Scale work (M6a)**

- Exact cache (`@cache`) with per-tenant keys by default; hits and saved cost show in `epigram costs`.
- Background jobs (`@job`) with leases, checkpoints and `/jobs` endpoints, and job webhooks.

**Tools and agent runs (M6)**

- `@tool` functions in `app/tools/`. Each says with `writes=` whether it changes data. `epigram generate tool <name>` writes
  one, and a problem in a tool file is F215.
- `ctx.model.run(messages, tools=[...], max_steps=8, max_cost_usd=None)` in `@chat` and `@generate` routes, with Anthropic,
  OpenAI-compatible and local GGUF models.
- A call that changes data waits for a person, for up to 24 hours. `GET /runs/{id}` shows it, `POST /runs/{id}/approve` and
  `/reject` decide. The key that started a run cannot decide on it.
- A key scope `approve`: `epigram keys create --tenant <tenant> --scope approve`.
- Runs are saved in `metadata.db` and go on after a restart. A change that was cut off is never repeated automatically: the
  run becomes `needs_review` and a person decides.
- The response header `X-Epigram-Run-Id` has the id of the run before any text arrives.
- When a run ends, `[storage] log_prompts` applies to its stored messages, arguments, results and answer: `off` deletes them,
  `redacted` masks personal data, `full` keeps them. An open run keeps its text, because it needs it to go on.
- A decision names the `status` of the call that the person saw, `waiting` or `unknown`. If it is different now, the answer is
  409 `run_conflict` and nothing runs.
- The SSE event `tool`, the response field `run`, the error code `run_conflict` (409), the trace span `epigram.tool` without
  arguments, and log records with the method `RUN` for what a run does after its request.
- `epigram openapi` and `/openapi.json` describe the `/runs` endpoints, the `tool` event and the `run` field.
- The MCP tool `epigram_generate` has the kind `tool`.
- `/runs` and everything below it is a reserved path. A route file there is refused at startup.

**Any model (M8)**

- `@predict` typed routes for ML and DL models.
- ONNX Runtime engine with micro-batching (optional extra `onnx`), a Python model runner, and a generic HTTP adapter
  for other AI APIs, with per-call and per-unit pricing.

**Project layout**

- An optional hexagonal layout (`app/domain/`, `app/ports/`, `app/adapters/`) with `epigram generate port` and
  `epigram generate adapter`.

### Security

- Secure by default: every route gets auth, rate limits, budgets, input and output caps and a timeout. Turning one off
  needs an explicit `unsafe_*` option, which is recorded in the risk ledger (`.epigram/ledger.json`).
- Provider keys come only from environment variables, never from `epigram.toml`, and are redacted from logs and errors.
- Logs are PII-redacted by default. The default output guard masks secrets. A request that a guard flagged keeps no text
  in the logs unless `[guard] log_flagged_text` is on.
- A `system` message in the body of a request or in the payload of a job is refused with 422, so a client cannot
  replace the system prompt. `unsafe_client_system=True` allows it on a route.
- Per-tenant provider keys (BYOK) are encrypted at rest with AES-256-GCM under a master key that is never stored
  (optional extra `byok`).
- Chat tokenization on the local engine keeps message content from becoming control tokens.
- Job webhooks go only to declared endpoints and are signed with HMAC-SHA256.
- `epigram test` blocks hosted model calls. Log and trace text in MCP output is marked as untrusted.
- The C++ core tests run under AddressSanitizer, UndefinedBehaviorSanitizer and ThreadSanitizer, and the event log
  recovery, PII scanner, blocklist and egress scanner have libFuzzer targets.

### Known limitations

- **What was checked for this release.** The C++ core tests, the Python suite and the sanitizer builds ran on macOS (Apple
  silicon). The core tests, the Python suite and short fuzz runs (about 60 seconds per target) also ran on Linux ARM. On
  GitHub's machines, the tests and sanitizer builds run on macOS (Apple silicon) and Linux x86_64, and the fuzz runs on
  Linux x86_64. Two tests that need a local embedding model have not run. Studio was checked in Chrome only.
- **One performance budget is missed.** `byok_cpu_ratio` measured 1.02 to 1.08 against a limit of 1.05: a request with a
  tenant's own provider key costs slightly more CPU than one with the key from the environment. `blocklist_4k` (19.0 to
  19.7 µs, limit 20) and `gateway_cpu_vs_floor` (1.34 to 1.38, limit 1.4) pass close to their limits. All numbers are on
  the [Benchmarks](docs/content/contributing/benchmarks.md) page, measured on 2026-12-27 on battery power.
- **Platforms.** Development and every recorded measurement use macOS on Apple silicon (arm64) with Metal. CI also
  builds and tests on Linux x86_64 (CPU). CUDA exists behind a build flag and is not tested. Windows is not supported.
  The macOS wheels need macOS 13.3 or later. The Linux wheels are for x86_64 and need glibc 2.31 or newer (Ubuntu 20.04,
  Debian 11, Red Hat 9 or later); on an older system, build from source.
- **No package index release.** v0.1.0 ships as a source distribution and wheels attached to a GitHub Release. The
  Dockerfile written by `epigram build` installs from that release; point it at a wheel with `EPIGRAM_REQUIREMENT`. The eval
  workflow in new projects installs from an index by default: edit its install line.
- **`epigram deploy`** has been tested end to end against a container that acts as the server (real SSH and Docker, Linux on
  ARM), not yet against a rented server or on x86_64. Each switch makes
  the app unavailable for a short time, because the data folder has one server process.
- **Docker image builds** have been verified on Linux ARM with a locally built wheel. Installing epigram from the GitHub
  release inside the image can only be checked once the release exists. Local embeddings are untested.
- **Mock model and evals.** The mock model answers every prompt the same way, so an eval suite on the mock model
  proves that the suite runs, not that a prompt is good. The CI eval gate needs a real model to catch a worse prompt.
- **PII rules.** The NIK and NPWP rules are not verified against an official source. A bare unformatted NPWP with no
  keyword nearby is not masked. Blocklists fold ASCII case only.
- **Guards** lower the risk. They do not stop prompt injection or jailbreaks. The injection rules know English and
  Indonesian wording only, and a paraphrase passes. Code in an answer gets no exemption from the image check: use
  `images = "observe"` on routes that answer with code or HTML.
- **Agent runs.** `ctx.model.run` is refused on routes with an output schema, a custom output guard or moderation that
  blocks, and on public routes. Approval has no opt-out.
- An open run is saved unredacted, whatever `log_prompts` says. A finished one is deleted after `log_retention_days`.
- `GET /runs/{id}` gives the stored answer, so with `log_prompts = "redacted"` personal data in it is masked. With `off` the
  answer of a run that ended after its request is in memory only, and a restart loses it.
- **Services in jobs.** A background job cannot receive a service, a port or `Config` as a parameter, and `epigram check` does
  not report the mistake: startup does (F206). The [jobs guide](docs/content/guides/jobs-and-batch.md) shows what to do
  instead. Support is planned for v0.2.
- **`llm_judge`** sends outputs to a hosted model unredacted (reported as F805 and recorded in the risk ledger).
- **Thinking models on the local engine.** epigram does not separate a local model's thinking from its answer. When a model
  writes its thinking as text, it can be sent to the user as part of the answer, and it counts towards `max_tokens`. This has
  not been tested with a thinking model. Support is planned for v0.2.
- **Not in this release:** document search (RAG), the semantic cache, LoRA fine-tuning (M7), plugins and `epigram upgrade`.
- The job and webhook metrics (`epigram_job_runs_total` and `epigram_webhook_deliveries_total`) are exposed but not yet
  recorded. `@cache(semantic=...)` raises `TypeError` instead of a diagnostic.
- `epigram run --workers` with more than one worker is refused (F904).
- `epigram dev` can miss a reload when a route file is edited twice within one second with the same size.

[0.1.1]: https://github.com/maulana1k/epigram/releases/tag/v0.1.1
[0.1.0]: https://github.com/maulana1k/epigram/releases/tag/v0.1.0
