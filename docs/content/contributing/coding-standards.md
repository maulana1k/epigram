# Coding Standards

Rules for Python, C++ and commits in epigram, written so that both people and AI agents can follow them.

## General

- The architecture docs and decision records describe the design. If they and the code disagree, report it and fix one of them in the same pull request.
- Follow the existing pattern in the module you touch. If you break the pattern, say why in the pull request.
- Small pull requests: one plan task, or one fix.
- No secrets in code, tests, fixtures or logs. Provider keys come from environment variables only.
- Convention magic fails fast: startup errors name the file and parameter.

## Python

| Rule | Detail |
|---|---|
| Version | Python 3.11 or newer |
| Typing | Full type hints on public functions; public request and response types are Pydantic models |
| Async | I/O is async; never block the event loop. CPU work goes to `epigram-core` or a thread |
| Errors | Raise epigram error types that map to the codes in [Errors and HTTP](../api-reference/errors-and-http.md). Never return raw provider errors to clients |
| Logging | Use the epigram logger. Never log prompts, outputs or keys directly: they go through redaction |
| Storage | Uniqueness by database constraints, not check-then-insert; short transactions |
| Lint | ruff (decision D4): `make lint` |

## C++ (epigram-core)

| Rule | Detail |
|---|---|
| Standard | C++20, namespace `epigram`, built with CMake |
| Bindings | nanobind, module `epigram._core`. Bindings convert error codes into typed Python exceptions |
| Errors | Hot paths return `Result<T>` or `Status` and never throw. See the [codes](../architecture/epigram-core.md#result-and-status-codes) |
| State | No global mutable state. Thread-safety is documented per class |
| Threads | Never call into Python from C++ threads. Hand results over through rings and the notifier |
| GIL | Long calls (model load, embedding batches) release the GIL |
| Warnings | Clean under `-Wall -Wextra -Wconversion` |
| Safety | The core tests run under ASan and UBSan, and under TSan. See [Testing](testing.md#c-core) |
| Input | Every input has an explicit length. Parsers and scanners of untrusted bytes have a libFuzzer target |
| llama.cpp | All llama.cpp calls live in `llama_backend.cpp`. Do not call it from anywhere else |

See [epigram-core (C++)](../architecture/epigram-core.md) for module responsibilities and [Inference Engine](../architecture/inference-engine.md) for the engine.

## Layout

```text
core/                  C++20 sources, headers and tests
python/epigram/        Python package
tests/                 pytest suites
examples/              example apps
third_party/llama.cpp  pinned git submodule
bench/                 benchmarks
```

## Commits and pull requests

- Commit message: short imperative subject (`ratelimit: add token bucket refill`), body explains why.
- Pull request description: plan task id, what changed, test output, docs pages updated.

## Related

- [Testing](testing.md)
- [AI-Assisted Development](ai-assisted-development.md)
