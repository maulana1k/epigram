# Development Setup

How to get the epigram repository running on your machine and where everything lives.

Only working on the docs? You need Python and no package installs: go to [Run the docs locally](#run-the-docs-locally).

## Requirements

| Tool | Why |
|---|---|
| Python 3.11 or newer (`make venv` uses 3.14 by default) | The framework, the docs server and the docs checker |
| A C++20 compiler (gcc or clang) | `epigram-core` |
| [uv](https://docs.astral.sh/uv/) | Creates `.venv` and installs packages. It must be on your `PATH`, or pass `UV=/path/to/uv` |
| CMake | Building `epigram-core` and llama.cpp |
| make | Common tasks, which wrap `uv` and CMake |
| git | Version control and the llama.cpp submodule |

Dependencies are installed into `.venv` (decision D4):

- at run time: Starlette, uvicorn, Pydantic v2 and httpx;
- to build: CMake, nanobind and scikit-build-core;
- for development: pytest and ruff.

## Build and test

### 1. Get llama.cpp

Run this in your clone of the repository:

```bash
git submodule update --init third_party/llama.cpp
```

The pinned version and the upgrade procedure are in `third_party/README.md`.

### 2. Create the virtual environment

```bash
make venv
```

This creates `.venv` with Python 3.14, the build tools, and epigram in editable mode with the dev, byok and onnx extras. For another Python version, run `make venv PYTHON_VERSION=3.11`.

`onnxruntime` has no wheel for Intel macOS or musl Linux. There, run `make venv build EXTRAS=dev,byok`; the ONNX tests then skip.

### 3. Build

```bash
make build
```

This rebuilds `epigram._core` and the C++ dev tree in `build/dev`. The first build also compiles llama.cpp (static, Metal on Apple), which takes a few minutes. Later builds are incremental.

### 4. Run the tests

```bash
make test
```

This runs the C++ core tests, then pytest. Tests that need a model are skipped unless you point `EPIGRAM_TEST_MODEL` at a GGUF file:

```bash
EPIGRAM_TEST_MODEL=<path-to-model.gguf> .venv/bin/pytest -q
```

### 5. Lint

```bash
make lint
```

This runs `ruff check python tests bench scripts`.

## More make targets

| Target | What |
|---|---|
| `make test-core` | C++ core tests only |
| `make test-asan` | C++ core tests under ASan and UBSan (`build/asan`) |
| `make test-tsan` | C++ core tests under TSan (`build/tsan`) |
| `make test-stress` | Repeat the ring and notifier stress tests (`STRESS_RUNS`, default 20) |
| `make fuzz` | Run the five libFuzzer targets, `FUZZ_SECONDS` each (default 60). Needs clang with libFuzzer |
| `make bench` | Run the scripts in `bench/`; see [Benchmarks](benchmarks.md) |
| `make bench-server` | Build `llama-server` from the pinned llama.cpp for the comparison benchmark |

## Build for your own CPU

Builds are portable by default, the same way the release wheels are:

| CMake option | Default | Effect when `ON` |
|---|---|---|
| `EPIGRAM_NATIVE` | `OFF` | Compiles llama.cpp with `-march=native`, for the CPU of this machine |
| `EPIGRAM_OPENMP` | `OFF` | Compiles llama.cpp with OpenMP |

For a local build tuned to your CPU, pass the option through `CMAKE_ARGS`, which both the editable install and the `build/dev` tree read:

```bash
CMAKE_ARGS="-DEPIGRAM_NATIVE=ON" make build
```

The option is stored in the CMake cache of `build/dev`, so pass `-DEPIGRAM_NATIVE=OFF` to go back.

> **Warning:** Never build a wheel you share with `EPIGRAM_NATIVE=ON`. It can stop with an illegal instruction on another CPU.

## Run the docs locally

```bash
make docs
```

Open http://localhost:3000. Pages are read from `docs/content/` on every load, so edit a Markdown file and refresh the browser.

Check the docs before you commit:

```bash
make docs-check
```

It fails on missing pages, broken links or anchors, unknown code fence languages, raw HTML, em-dashes and a stale [docs bundle](ai-assisted-development.md#the-docs-bundle).

## Repository layout

```text
AGENTS.md                 instructions for AI coding agents (read first)
CLAUDE.md                 points Claude Code at AGENTS.md
CONTRIBUTING.md           short human entry point
Makefile                  venv, build, test, sanitizers, bench, lint, docs, docs-check
pyproject.toml            scikit-build-core build and dependencies
CMakeLists.txt            epigram_core, epigram._core (nanobind), core tests
core/                     C++20 epigram-core: ratelimit, tokcount, ring, notifier, evlog, pii, blocklist, egress, engine
python/epigram/           Python package: conventions, runtime, models, storage, CLI, Studio, templates
tests/                    Python tests (unit, integration, model-gated, recordings)
bench/                    benchmarks, including compare_llama_server.py
examples/support-bot/     example app used by the docs
third_party/llama.cpp     git submodule pinned to one commit
scripts/check_docs.py     docs linter
docs/
  index.html, assets/     the docs website (no dependencies)
  content/                every docs page, in Markdown, plus nav.json
  WRITING.md              docs style and Markdown rules
```

Build outputs go to `build/` and the virtual environment to `.venv/`; both are ignored by git. Resolved dependency versions are recorded in `uv.lock`.

The C++ is built with CMake and exposed to Python by nanobind as `epigram._core`. `pyproject.toml` uses scikit-build-core, and `make build` compiles the core and llama.cpp.

## Day-to-day loop

1. Pick an issue or a task from the current milestone plan.
2. Create a branch: `m1/ratelimit-buckets`, `docs/caching-guide`.
3. Make the change with its tests and docs.
4. Run `make lint`, `make test` and `make docs-check`.
5. Open a pull request that says which plan task it closes and shows test output.

## Related

- [AI-Assisted Development](ai-assisted-development.md)
- [Coding Standards](coding-standards.md)
- [Testing](testing.md)
