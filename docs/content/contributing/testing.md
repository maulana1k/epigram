# Testing

What epigram tests, how, and what counts as proof that a change works.

## Proof rules

- A change is done when its tests pass **and** you have run them. Paste the output in the pull request.
- Integration tests run against real SQLite files and real event log segments. Mocked storage is not proof.
- Provider calls in CI use recorded streams (record/replay), never live APIs.
- Performance claims need a before and after number from the [load scenario](#load-and-speed).

## Test layers

| Layer | What it covers | Run it |
|---|---|---|
| [C++ core](#c-core) | Each `epigram-core` module | `make test-core` |
| [Fuzzing](#fuzzing) | Parsers and scanners that read untrusted bytes | `make fuzz` |
| [Python](#python) | Config, routing, adapters, and whole apps in process | `.venv/bin/pytest -q` |
| [Models](#tests-with-a-real-model) | The engine and local models, with a real GGUF file | `EPIGRAM_TEST_MODEL=<path> .venv/bin/pytest -m model` |
| [Load and speed](#load-and-speed) | Gateway overhead and engine speed | `make bench` |
| Evals | Behaviour of an app | `epigram eval <suite>` |
| Example app | `examples/support-bot` | `epigram test` inside the folder |
| Docs | Documentation | `make docs-check` |

- **Evals.** `epigram eval` runs the suites under `evals/`. Its own tests use the mock model. New `chat` projects get a CI workflow that runs their suites.
- **Example app.** Its tests run on the mock model. The local-profile test needs a model file.

### C++ core

One test binary, `epigram_core_tests`, runs in four ways:

| Command | How |
|---|---|
| `make test-core` | Plain build |
| `make test-asan` | ASan and UBSan build |
| `make test-tsan` | TSan build |
| `make test-stress` | Repeated ring and notifier stress runs |

### Fuzzing

`make fuzz` runs each libFuzzer target for a fixed time budget: `evlog` recovery, the PII scanner, the streaming PII scanner, the blocklist and the egress scanner.

It needs a clang with libFuzzer. Apple clang does not ship it, so on macOS the same entry points run on fixed inputs inside the core tests, for example in `evlog_fuzz_recover_smoke`.

### Python

| Part | Where | How |
|---|---|---|
| Unit | `tests/unit/` | Config, conventions, adapters and decorators, with a mock provider that scripts deltas, errors and slow chunks |
| Conventions | `tests/fixtures/apps/` | Fixture apps that must fail at startup with the right file and parameter in the error |
| Record/replay | `tests/recordings/` | Real provider streams, recorded once and replayed in CI with no network and no cost |
| Integration | `tests/integration/` | The whole app in process, with real SQLite and event log files |

The integration tests cover auth, rate limit, stream, fallback, log, costs, CLI, Studio and end-to-end runs.

### Tests with a real model

These tests are in `tests/model/` and are marked `model`. They are skipped unless a variable names a model file:

| Variable | Needed by |
|---|---|
| `EPIGRAM_TEST_MODEL` | All of them, unless a row below says otherwise. The path of a GGUF file |
| `EPIGRAM_TEST_EMBED_MODEL` | Embedding tests need this one as well |
| `EPIGRAM_TEST_GUARD_MODEL` | Safety model tests need this one instead. The path of a Qwen3Guard-Gen GGUF file |

### Load and speed

- **Gateway:** `bench/gateway_load.py` runs 100 concurrent streaming clients on a mock provider. It measures added p99 latency (target under 2 ms) and throughput.
- **Engine:** `bench/compare_llama_server.py` compares with `llama-server`. The M2 targets are acceptance criteria.

See [Benchmarks](benchmarks.md) for the method and the results.

## Test data

- **PII corpus**: synthetic text with known PII spans (emails, phones, cards that pass Luhn, NIK, NPWP, IBAN, secrets) and their positions, in `tests/fixtures/pii/` (see its README). Used for recall checks and log redaction checks. Never use real personal data.
- **Chunk-boundary fuzzing**: the same corpus split at seeded random chunk boundaries and streamed through a guarded route, to check that streaming masking leaks no span of it (`tests/integration/test_m3_exit.py`). `EPIGRAM_M3_CHUNKINGS` sets the chunkings per line: default 25, and 1,000 for the M3 exit run.
- **Recorded streams**: stored under `tests/recordings/` with any keys and personal data removed before commit.

## Writing tests for an epigram app

Use `epigram.testing`. Tests are async functions marked `pytest.mark.anyio`, with these fixtures:

| Fixture | Gives you |
|---|---|
| `epigram_app` | The app, started with the `test` profile and a temporary data directory |
| `client` | An HTTP client for the app that sends an admin key |
| `mock_model(name, script)` | Replaces a model, and its canary, with a scripted one |

Hosted model calls are blocked while the plugin is loaded ([F606](../api-reference/diagnostics.md#f606)). A test opts in with `@pytest.mark.allow_hosted`.

[Build a support assistant](../walkthroughs/support-assistant.md#10-write-tests) has a test file to copy. See also [CLI](../api-reference/cli.md) (`epigram test`) and `examples/support-bot/tests/`.

## Naming

- Python: `tests/<area>/test_<behaviour>.py`, test functions named for the behaviour, e.g. `test_rate_limit_returns_retry_after`.
- C++: `core/tests/test_<module>.cpp`, cases named `<module>_<behaviour>`.

## Related

- [Coding Standards](coding-standards.md)
- [Roadmap](roadmap.md)
- [Observability](../guides/observability.md)
