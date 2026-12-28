# AGENTS.md

Instructions for AI coding agents (Claude Code, Codex, Cursor and others) working in this repository. Read this first.

## What this repo is

epigram: a batteries-included Python framework for AI backends with a C++20 core (epigram-core) and an embedded llama.cpp
inference engine. Status: **v0.1.0**, the first public release. It includes milestones M0 (conventions), M1 (gateway),
M2 (local inference), M3 (guard), M4 (observe), M5 (improve), M8 (any model) and most of M6 (exact cache, jobs,
webhooks, tools and agent runs), plus the agent kit, `epigram mcp`, the agent benchmark, the policy pack, the risk ledger
and performance budgets. What is planned next is in `docs/content/contributing/roadmap.md`.

## Sources of truth, in order

1. The code and its tests: what epigram does today.
2. `docs/content/architecture/` and `docs/content/contributing/decisions.md`: the architecture, accepted decisions
   and **open questions**.
3. The rest of `docs/content/`: user and contributor docs. Must agree with 1 and 2.

If the docs and the code disagree, report the conflict; do not silently pick one.

## Hard rules

- **Do not make design decisions.** If the architecture docs, the decisions page or the plan for your change is silent
  or unclear, stop and report the question. Never invent public API names, parameters, defaults, error codes or file formats.
- Never put secrets, real personal data or provider keys in code, tests, fixtures, docs or logs.
- Never invent package versions, model IDs or prices. Use placeholders (`<model-id>`).
- Docs are part of every change: update affected pages in `docs/content/` and run `make docs-check`.
- Proof means real output: run the tests and paste the output. Integration tests use real SQLite and real event-log
  files, not mocks.
- C++ code: follow the rules in `docs/content/contributing/coding-standards.md` (C++20, `Result<T>`/`Status` without
  exceptions on hot paths, explicit lengths, no global state, never call Python from C++ threads, all llama.cpp calls in
  `llama_backend.cpp`) and run the sanitizer build.

## Workflow

Plan, implement, review: see `docs/content/contributing/ai-assisted-development.md` for the phases, what each must
produce, and prompt templates.

## Commands

Run Python tools from `.venv` (`.venv/bin/python`, `.venv/bin/pytest`, `.venv/bin/ruff`, `.venv/bin/epigram`).

| Command | What |
|---|---|
| `make venv` | Create `.venv` with `uv`, install build tools, install epigram editable with the dev, byok and onnx extras |
| `make build` | Rebuild the `epigram._core` extension (editable install) and the C++ dev tree in `build/dev` |
| `make test` | C++ core tests, then pytest |
| `make test-core` | C++ core tests only |
| `make test-asan`, `make test-tsan` | C++ core tests under ASan + UBSan, or TSan |
| `make test-stress` | Repeat the ring and notifier stress tests |
| `EPIGRAM_TEST_MODEL=<path-to-model.gguf> .venv/bin/pytest -q` | Full Python suite including model-gated tests (`-m model` for only those); without the variable they are skipped |
| `make bench` | Run the scripts in `bench/` (see `docs/content/contributing/benchmarks.md`) |
| `make lint` | `ruff check python tests bench scripts` |
| `make docs` | Serve the docs site at http://localhost:3000 |
| `make docs-check` | Lint docs: missing pages, broken links and anchors, code fence languages, raw HTML, em-dashes |

An example app is in `examples/support-bot/` (`epigram test` inside it runs its tests).

## Writing docs

Follow `docs/WRITING.md`: Markdown subset, page structure, the **Planned** callout on unbuilt features, relative `.md`
links, plain English, no em-dashes, no classification labels.

## Layout

```text
AGENTS.md, CLAUDE.md, CONTRIBUTING.md, README.md, Makefile
docs/index.html, docs/assets/      docs website (static, no dependencies)
docs/content/                      every docs page + nav.json
docs/WRITING.md                    docs rules
scripts/check_docs.py              docs linter
pyproject.toml, CMakeLists.txt     scikit-build-core build, C++ targets
core/                              C++20 epigram-core (src, include, bindings, tests)
python/epigram/                    Python package
tests/                             pytest suites (unit, integration, model-gated)
examples/support-bot/              example app
bench/                             benchmarks (results/ is gitignored)
third_party/                       pinned submodules (llama.cpp); pin recorded in third_party/README.md
```
