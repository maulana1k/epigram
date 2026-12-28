# third_party

Vendored dependencies, each a git submodule pinned to one commit, and `licenses/`: the license texts of code that is
compiled into the wheel but has no license file of its own in this repository.

| File in `licenses/` | Copied from |
|---|---|
| `nanobind-LICENSE.txt` | `LICENSE` of the nanobind 3.1.0 package |
| `robin-map-LICENSE.txt` | The header comment of `ext/robin_map/include/tsl/robin_map.h` in the nanobind 3.1.0 package |
| `llamafile-sgemm-LICENSE.txt` | The header comment of `llama.cpp/ggml/src/ggml-cpu/llamafile/sgemm.cpp` |

`scripts/check_licenses.py` checks that a built wheel or sdist carries all of them.

## llama.cpp

| Field | Value |
|---|---|
| Path | `third_party/llama.cpp` |
| Upstream | https://github.com/ggml-org/llama.cpp |
| Tag | `b13571` |
| Commit | `8aa63a8885b334d2cc8c20bff1e477d50f0ebc1c` |
| Pinned on | 2026-12-21 |
| Reason | Initial pin: latest tagged release at implementation time |

Built from source by the top-level `CMakeLists.txt` (`add_subdirectory(... EXCLUDE_FROM_ALL)`), static, with Metal
(embedded library) on Apple and CUDA behind `EPIGRAM_CUDA`. Only the `llama` library is linked, into `epigram_core`.
All llama.cpp calls live in `core/src/llama_backend.cpp`.

### Upgrade procedure

1. `cd third_party/llama.cpp && git fetch --tags && git checkout <new-tag>`
2. Update the table above (tag, commit, date, reason).
3. Fix `core/src/llama_backend.cpp` for any API changes (no other file may call llama.cpp).
4. Check the licenses of the files that are compiled in: update `licenses/`, `NOTICE` and
   `scripts/check_licenses.py` for any new notice.
5. Rebuild and verify: `make build test bench`.
6. Commit the submodule bump, this file and the backend change together.
