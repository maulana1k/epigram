PORT ?= 3000
PYTHON_VERSION ?= 3.14
UV ?= uv
VENV := .venv
PY := $(VENV)/bin/python
CMAKE ?= cmake
JOBS ?= $(shell sysctl -n hw.ncpu 2>/dev/null || nproc 2>/dev/null || echo 4)
# Core tests can hang on a regression, so they run under timeout(1) (gtimeout from Homebrew coreutils on macOS).
TIMEOUT ?= $(shell command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null)
PERF_PROFILE ?= m5-16g
CORE_TIMEOUT ?= 300
STRESS_TIMEOUT ?= 120
STRESS_RUNS ?= 20
FUZZ_SECONDS ?= 60
RUN_LIMITED = $(if $(TIMEOUT),$(TIMEOUT) $(1),)
# Extra CMake definitions, such as CMAKE_ARGS="-DEPIGRAM_NATIVE=ON" for a local build tuned to this CPU. scikit-build-core
# reads the same environment variable for the editable install.
CMAKE_ARGS ?=

# Extras installed with epigram: dev tools, plus byok and onnx so their tests run. onnxruntime has no wheel for Intel
# macOS or musl Linux: there, pass EXTRAS=dev,byok (the ONNX tests then skip).
EXTRAS ?= dev,byok,onnx

# Create .venv, install build tools, then epigram in editable mode with $(EXTRAS).
venv:
	$(UV) venv $(VENV) --python $(PYTHON_VERSION) --allow-existing
	$(UV) pip install --python $(PY) scikit-build-core nanobind cmake
	$(UV) pip install --python $(PY) -e ".[$(EXTRAS)]" --no-build-isolation

# Rebuild the Python extension (editable install) and the C++ dev tree with core tests.
build:
	$(UV) pip install --python $(PY) -e ".[$(EXTRAS)]" --no-build-isolation
	$(CMAKE) -S . -B build/dev -DCMAKE_BUILD_TYPE=Release -DPython_EXECUTABLE=$(abspath $(PY)) $(CMAKE_ARGS)
	$(CMAKE) --build build/dev -j $(JOBS)

test: test-core
	$(PY) -m pytest

# C++ core tests (the test binary appears once core/tests has sources).
test-core:
	$(CMAKE) -S . -B build/dev -DCMAKE_BUILD_TYPE=Release -DPython_EXECUTABLE=$(abspath $(PY)) $(CMAKE_ARGS)
	$(CMAKE) --build build/dev -j $(JOBS)
	@if [ -x build/dev/epigram_core_tests ]; then $(call RUN_LIMITED,$(CORE_TIMEOUT)) build/dev/epigram_core_tests; else echo "test-core: no core tests yet"; fi

test-asan:
	$(CMAKE) -S . -B build/asan -DCMAKE_BUILD_TYPE=RelWithDebInfo -DEPIGRAM_SANITIZE=address -DPython_EXECUTABLE=$(abspath $(PY))
	$(CMAKE) --build build/asan -j $(JOBS)
	@if [ -x build/asan/epigram_core_tests ]; then $(call RUN_LIMITED,$(CORE_TIMEOUT)) build/asan/epigram_core_tests; else echo "test-asan: no core tests yet"; fi

test-tsan:
	$(CMAKE) -S . -B build/tsan -DCMAKE_BUILD_TYPE=RelWithDebInfo -DEPIGRAM_SANITIZE=thread -DPython_EXECUTABLE=$(abspath $(PY))
	$(CMAKE) --build build/tsan -j $(JOBS)
	@if [ -x build/tsan/epigram_core_tests ]; then $(call RUN_LIMITED,$(CORE_TIMEOUT)) build/tsan/epigram_core_tests; else echo "test-tsan: no core tests yet"; fi

# Ring and notifier stress tests, repeated in the optimized build: catches rare ordering bugs and hangs.
test-stress:
	$(CMAKE) -S . -B build/dev -DCMAKE_BUILD_TYPE=Release -DPython_EXECUTABLE=$(abspath $(PY)) $(CMAKE_ARGS)
	$(CMAKE) --build build/dev -j $(JOBS) --target epigram_core_tests
	@for i in $$(seq 1 $(STRESS_RUNS)); do \
	  for t in ring_spsc_stress notifier_no_lost_wakeup; do \
	    $(call RUN_LIMITED,$(STRESS_TIMEOUT)) build/dev/epigram_core_tests $$t > /dev/null || { echo "test-stress: $$t failed on run $$i"; exit 1; }; \
	  done; \
	done; echo "test-stress: $(STRESS_RUNS) runs of ring_spsc_stress and notifier_no_lost_wakeup passed"

# libFuzzer runs of the evlog recovery, PII, blocklist and egress scanner targets, FUZZ_SECONDS each (needs a clang
# that ships libFuzzer, such as Linux clang).
fuzz:
	CC=clang CXX=clang++ $(CMAKE) -S . -B build/fuzz -DCMAKE_BUILD_TYPE=RelWithDebInfo -DEPIGRAM_SANITIZE=address -DPython_EXECUTABLE=$(abspath $(PY))
	$(CMAKE) --build build/fuzz -j $(JOBS) --target fuzz_evlog_recover fuzz_pii fuzz_pii_stream fuzz_blocklist fuzz_egress
	mkdir -p build/fuzz/corpus build/fuzz/corpus_pii build/fuzz/corpus_pii_stream build/fuzz/corpus_blocklist build/fuzz/corpus_egress
	build/fuzz/fuzz_evlog_recover -max_total_time=$(FUZZ_SECONDS) build/fuzz/corpus
	build/fuzz/fuzz_pii -max_total_time=$(FUZZ_SECONDS) build/fuzz/corpus_pii
	build/fuzz/fuzz_pii_stream -max_total_time=$(FUZZ_SECONDS) build/fuzz/corpus_pii_stream
	build/fuzz/fuzz_blocklist -max_total_time=$(FUZZ_SECONDS) build/fuzz/corpus_blocklist
	build/fuzz/fuzz_egress -max_total_time=$(FUZZ_SECONDS) build/fuzz/corpus_egress

bench:
	@for f in bench/*.py; do [ -e "$$f" ] || continue; echo "== $$f"; $(PY) "$$f" || exit 1; done

# llama-server from the pinned llama.cpp submodule, in its own build dir (the main build keeps the server OFF).
# Used by bench/compare_llama_server.py. Metal on for macOS, like the main build. Needs no HTTPS or UI.
bench-server:
	$(CMAKE) -S third_party/llama.cpp -B build/bench-server -DCMAKE_BUILD_TYPE=Release \
	  -DLLAMA_BUILD_SERVER=ON -DLLAMA_BUILD_TOOLS=ON -DLLAMA_BUILD_COMMON=ON -DLLAMA_BUILD_APP=OFF \
	  -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_OPENSSL=OFF -DBUILD_SHARED_LIBS=OFF \
	  -DGGML_METAL=$(if $(filter Darwin,$(shell uname -s)),ON,OFF) -DGGML_METAL_EMBED_LIBRARY=ON
	$(CMAKE) --build build/bench-server -j $(JOBS) --target llama-server
	@echo "bench-server: build/bench-server/bin/llama-server"

# Performance budgets (bench/budgets.toml): fast set needs no model; full adds the llama-server comparison (EPIGRAM_BENCH_MODEL).
perf-gate:
	$(PY) bench/perf_gate.py --set fast --profile $(PERF_PROFILE)

perf-gate-full:
	$(PY) bench/perf_gate.py --set full --profile $(PERF_PROFILE)

lint:
	$(PY) -m ruff check python tests bench scripts

bench-agent:
	$(PY) bench/agent/run.py --agent $${AGENT:-fake} --tasks $${TASKS:-all} --trials $${TRIALS:-1} --kit $${KIT:-on}

api-manifest:
	$(PY) -m epigram.api_manifest --write

# Serve the docs website locally (no dependencies beyond Python 3).
docs:
	@echo "epigram docs: http://localhost:$(PORT)"
	python3 -m http.server $(PORT) --bind 127.0.0.1 --directory docs

# Check every nav.json page exists and every relative .md link resolves.
docs-check:
	python3 scripts/check_docs.py

.PHONY: venv build test test-core test-asan test-tsan test-stress fuzz bench bench-server perf-gate perf-gate-full lint api-manifest bench-agent docs docs-check
