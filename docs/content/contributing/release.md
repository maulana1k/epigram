# Release Checklist

The steps to cut a release, from the open decisions to the published GitHub Release and docs site. Written for v0.1.0, the first public release.

Work through the sections in order. Each step names the command to run and what must be true before you move on. Record the numbers you measure in the pull request that prepares the release.

## 1. Decisions

These must be settled before anything is tagged.

| Decision | State for v0.1.0 |
|---|---|
| Project name | Brand "Epigram"; import package and CLI `epigram`; environment prefix `EPIGRAM_`; distribution `epigram` |
| License | Apache-2.0 (`LICENSE`, `NOTICE`) |
| Security contact | GitHub private vulnerability reporting, with a first reply within 7 days (`SECURITY.md`) |
| Publish targets | A GitHub repository with a GitHub Release, and the docs and landing site on GitHub Pages. No package index |
| Repository URLs | `https://github.com/maulana1k/epigram`: Repository, Issues and Changelog in `[project.urls]` of `pyproject.toml`, and the release link in `CHANGELOG.md` |
| Address of the docs site | `https://maulana1k.github.io/epigram/`, with the landing page at `https://maulana1k.github.io/epigram/home/`: Homepage and Documentation in `[project.urls]`, and `README.md` |

## 2. Verification wave

Run on a quiet machine with nothing else running. Kill every server you start. All of these must pass.

```bash
make test-core
set -o pipefail; nice -n 10 .venv/bin/python -m pytest -q
make test-asan
make test-tsan
EPIGRAM_M3_CHUNKINGS=1000 nice -n 10 .venv/bin/python -m pytest -q -s tests/integration/test_m3_exit.py::test_zero_leaks_fuzzed_chunks
make fuzz FUZZ_SECONDS=600
EPIGRAM_TEST_MODEL=<path-to-model.gguf> .venv/bin/python -m pytest -q -m model
make perf-gate
make perf-gate
make perf-gate
EPIGRAM_BENCH_MODEL=<path-to-model.gguf> make perf-gate-full
make bench-agent
python3 scripts/build_llms.py
python3 scripts/check_docs.py
```

Notes:

- `make fuzz` needs a clang that ships libFuzzer. Apple clang does not, so run it on Linux (the `fuzz` job of CI does the same at 60 seconds per target).
- `make perf-gate` runs three times on the reference machine. A miss is either optimised or amended with a decision record. See [Benchmarks](benchmarks.md).
- Watch the budgets that are close to their limits: `byok_cpu_ratio`, `blocklist_4k`, `canary_cpu_ratio` and `gateway_cpu_vs_floor` in the fast set.
- Run `make lint` as well, and commit any change `build_llms.py` makes.

## 3. Build and smoke test

Build the sdist and a wheel, then install the wheel into a clean virtual environment outside the repository.

```bash
git submodule update --init third_party/llama.cpp
python3 -m pip install build
python3 -m build --sdist --wheel --outdir dist
tar -tzf dist/*.tar.gz | less
python3 scripts/check_licenses.py dist/*.tar.gz dist/*.whl
python3 -m venv /tmp/release-smoke
/tmp/release-smoke/bin/pip install dist/*.whl
cd "$(mktemp -d)"
/tmp/release-smoke/bin/epigram --version
/tmp/release-smoke/bin/epigram new smoke-app
cd smoke-app
/tmp/release-smoke/bin/epigram check
```

### Check the result

| Check | Expected |
|---|---|
| `epigram --version` | The release version, from `python/epigram/_version.py` (the single source for `pyproject.toml` and CMake) |
| `epigram check` | 0 errors on the new project, which runs on the mock model |
| The file list of the sdist | `core/`, `python/`, the llama.cpp subset and the license files. Nothing from `models/`, `build/`, `docs/`, `tests/` or `.claude/` |
| `check_licenses.py` | `ok` for both files |
| `CMAKE_ARGS` | Unset, so the wheel was not built with `EPIGRAM_NATIVE=ON` |
| Symbols of the `_core` library inside the wheel | Only `PyInit__core`, and no `ggml_` or `llama_` symbols |

- **File list.** It is set in `[tool.scikit-build.sdist]` in `pyproject.toml`.
- **Licenses.** `ok` means that each file carries the license text of every component that is compiled in or shipped, that `NOTICE` names them, and that the wheel holds no shared library except `_core`.
- **Symbols.** List them with `nm -gU` on macOS or `nm -D --defined-only` on Linux. On macOS the link step hides the embedded Metal library markers too.

Then check that a wheel built from the sdist alone works too:

```bash
python3 -m pip wheel dist/*.tar.gz --no-deps -w /tmp/sdist-wheel
```

### Run the release workflow once by hand

The `release` workflow (`.github/workflows/release.yml`) repeats this for every supported platform and Python version with cibuildwheel. Run it by hand once ("Run workflow") before tagging. A manual run builds and tests but does not release.

- Linux wheels go through `auditwheel repair` for `manylinux_2_31_x86_64` and macOS wheels through `delocate`. The Linux wheels need glibc 2.31 or newer and are tested on Ubuntu 20.04, which has exactly that version.
- llama.cpp is built without OpenMP (`EPIGRAM_OPENMP` is `OFF`), so the Linux wheel carries no vendored `libgomp`.
- macOS wheels are built for macOS 13.3 (`MACOSX_DEPLOYMENT_TARGET`), the first version with the Accelerate functions that ggml calls.

## 4. Package index dry run (later releases)

v0.1.0 is not published to a package index. When a later release is, first upload to TestPyPI with Trusted Publishing, install from there into a clean virtual environment, and repeat the smoke test of section 3. The commented `pypi` job in the `release` workflow describes the setup.

## 5. Tag and release

1. Set the release date in `CHANGELOG.md` and make sure its known limitations match the results of section 2.
2. Check that `REPOSITORY_URL` in `python/epigram/cli/cmd_build.py` names the repository. Images built by `epigram build` and `epigram deploy` install epigram from its GitHub release.
3. Commit, then tag the release commit: `git tag -a v0.1.0 -m "v0.1.0"`.
4. Push the tag. The `release` workflow checks that the tag matches the version, builds the sdist and wheels, smoke-tests each wheel, and creates a draft GitHub Release with the files.
5. Read the draft: notes, file list, one wheel per platform and Python version. Publish it.
6. Build one image without `EPIGRAM_REQUIREMENT` to check that the release page is found.
7. Before the announcement, turn on private vulnerability reporting in the repository settings, and check that the "Report a vulnerability" button is on the Security tab. Without it, the link in `SECURITY.md` does not work.

## 6. Docs hosting

1. Enable GitHub Pages for the repository with GitHub Actions as the source.
2. Run the `docs` workflow (`.github/workflows/docs.yml`). It runs the docs check, then deploys the docs site and the landing page.
3. If the address of the site changes, update Homepage and Documentation in `[project.urls]` in `pyproject.toml`, and `README.md`.
4. The bundled agent docs (`llms.txt`) link pages relative to the site (`content/<page>.md`). `python3 scripts/build_llms.py --base-url <docs-url>/content` writes absolute links instead, but `scripts/check_docs.py` checks the relative form, so change both together or keep the relative links.

## Related

- [Roadmap](roadmap.md)
- [Testing](testing.md)
- [Benchmarks](benchmarks.md)
- [Development Setup](development-setup.md)
