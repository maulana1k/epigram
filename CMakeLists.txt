cmake_minimum_required(VERSION 3.24)
project(epigram LANGUAGES C CXX)

# Reuse compiled objects across builds and worktrees when ccache is installed (it is optional).
find_program(EPIGRAM_CCACHE ccache)
if(EPIGRAM_CCACHE AND NOT CMAKE_CXX_COMPILER_LAUNCHER)
  set(CMAKE_C_COMPILER_LAUNCHER ${EPIGRAM_CCACHE})
  set(CMAKE_CXX_COMPILER_LAUNCHER ${EPIGRAM_CCACHE})
endif()

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

# Single source of truth for the version: python/epigram/_version.py
file(STRINGS "${CMAKE_CURRENT_SOURCE_DIR}/python/epigram/_version.py" _epigram_version_line
     REGEX "^__version__ = \"[^\"]+\"")
string(REGEX REPLACE "^__version__ = \"([^\"]+)\".*" "\\1" EPIGRAM_VERSION "${_epigram_version_line}")

# Asserts and logs hold the path of their source file. Without this, a binary would carry the folder it was built in,
# and with it the user name of whoever built it.
foreach(_lang C CXX OBJC)
  add_compile_options("$<$<COMPILE_LANGUAGE:${_lang}>:-ffile-prefix-map=${CMAKE_CURRENT_SOURCE_DIR}/=>")
endforeach()

# ---------------------------------------------------------------- options
set(EPIGRAM_SANITIZE "" CACHE STRING "Sanitizer build: empty, address or thread")
set_property(CACHE EPIGRAM_SANITIZE PROPERTY STRINGS "" address thread)
if(DEFINED SKBUILD)
  set(_epigram_tests_default OFF)
else()
  set(_epigram_tests_default ON)
endif()
option(EPIGRAM_BUILD_TESTS "Build the C++ core tests" ${_epigram_tests_default})
option(EPIGRAM_METAL "Build llama.cpp with Apple Metal" ${APPLE})
option(EPIGRAM_CUDA "Build llama.cpp with CUDA" OFF)
# Portable by default: wheels must run on any CPU of their platform tag, not only the build machine. EPIGRAM_NATIVE=ON
# tunes llama.cpp for the build machine (-march=native / -mcpu=native) for local speed builds; never ship it.
option(EPIGRAM_NATIVE "Tune llama.cpp for the build machine's CPU (local builds only, not portable)" OFF)
# OpenMP off by default: ggml then uses its own thread pool, and a Linux wheel does not carry a vendored libgomp that
# could clash with another OpenMP runtime in the same process. EPIGRAM_OPENMP=ON for local builds that want it.
option(EPIGRAM_OPENMP "Build llama.cpp with OpenMP (local builds only)" OFF)

if(EPIGRAM_SANITIZE STREQUAL "address")
  # UBSan findings abort (no recover) so a test that triggers undefined behaviour fails.
  add_compile_options(-fsanitize=address,undefined -fno-sanitize-recover=undefined -fno-omit-frame-pointer)
  add_link_options(-fsanitize=address,undefined)
elseif(EPIGRAM_SANITIZE STREQUAL "thread")
  add_compile_options(-fsanitize=thread -fno-omit-frame-pointer)
  add_link_options(-fsanitize=thread)
elseif(NOT EPIGRAM_SANITIZE STREQUAL "")
  message(FATAL_ERROR "EPIGRAM_SANITIZE must be empty, address or thread (got '${EPIGRAM_SANITIZE}')")
endif()

set(EPIGRAM_WARNINGS -Wall -Wextra -Wconversion)

# Hidden symbols by default for everything built here (llama.cpp, ggml, epigram_core, nanobind): _core exports only its
# module init function, so the ggml_* and llama_* symbols of the static libraries cannot clash with another copy of
# llama.cpp loaded in the same process.
set(CMAKE_C_VISIBILITY_PRESET hidden)
set(CMAKE_CXX_VISIBILITY_PRESET hidden)
set(CMAKE_VISIBILITY_INLINES_HIDDEN ON)

# ---------------------------------------------------------------- llama.cpp (pinned submodule, see third_party/README.md)
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
set(LLAMA_BUILD_TESTS OFF CACHE BOOL "" FORCE)
set(LLAMA_BUILD_EXAMPLES OFF CACHE BOOL "" FORCE)
set(LLAMA_BUILD_TOOLS OFF CACHE BOOL "" FORCE)
set(LLAMA_BUILD_APP OFF CACHE BOOL "" FORCE)
set(LLAMA_BUILD_COMMON OFF CACHE BOOL "" FORCE)
# llama-server is only needed by the compare_llama_server benchmark.
set(LLAMA_BUILD_SERVER OFF CACHE BOOL "" FORCE)
set(LLAMA_OPENSSL OFF CACHE BOOL "" FORCE)
set(GGML_METAL ${EPIGRAM_METAL} CACHE BOOL "" FORCE)
set(GGML_METAL_EMBED_LIBRARY ${EPIGRAM_METAL} CACHE BOOL "" FORCE)  # self-contained wheel
set(GGML_CUDA ${EPIGRAM_CUDA} CACHE BOOL "" FORCE)
set(GGML_NATIVE ${EPIGRAM_NATIVE} CACHE BOOL "" FORCE)
set(GGML_OPENMP ${EPIGRAM_OPENMP} CACHE BOOL "" FORCE)
add_subdirectory(third_party/llama.cpp EXCLUDE_FROM_ALL)
# Upstream b13571: moshi.cpp uses llama_kv_cache without including its header, which only a unity build hides. Remove
# this when a later tag has the include.
set_property(SOURCE "${CMAKE_CURRENT_SOURCE_DIR}/third_party/llama.cpp/src/models/moshi.cpp" TARGET_DIRECTORY llama
  APPEND PROPERTY COMPILE_OPTIONS -include llama-kv-cache.h)

# ---------------------------------------------------------------- epigram_core
file(GLOB EPIGRAM_CORE_SOURCES CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/core/src/*.cpp")
if(EPIGRAM_CORE_SOURCES)
  add_library(epigram_core STATIC ${EPIGRAM_CORE_SOURCES})
  target_include_directories(epigram_core PUBLIC core/include PRIVATE core/src)
  target_compile_options(epigram_core PRIVATE ${EPIGRAM_WARNINGS})
  target_compile_definitions(epigram_core PUBLIC EPIGRAM_VERSION_STRING="${EPIGRAM_VERSION}")
  target_link_libraries(epigram_core PRIVATE llama ${CMAKE_DL_LIBS})
  # ONNX Runtime C API headers (vendored, see core/include/onnxruntime/README.md). The library is dlopen'ed at
  # runtime, so nothing links against it. SYSTEM: the headers are not ours to keep warning-free.
  target_include_directories(epigram_core SYSTEM PRIVATE core/include/onnxruntime)
else()
  # No core sources yet: header-only placeholder so dependants link the same way later.
  add_library(epigram_core INTERFACE)
  target_include_directories(epigram_core INTERFACE core/include)
  target_compile_definitions(epigram_core INTERFACE EPIGRAM_VERSION_STRING="${EPIGRAM_VERSION}")
endif()

# ---------------------------------------------------------------- Python module
find_package(Python 3.11 COMPONENTS Interpreter Development.Module REQUIRED)
execute_process(
  COMMAND "${Python_EXECUTABLE}" -m nanobind --cmake_dir
  OUTPUT_STRIP_TRAILING_WHITESPACE OUTPUT_VARIABLE nanobind_ROOT)
find_package(nanobind CONFIG REQUIRED)

nanobind_add_module(_core NB_STATIC core/bindings/module.cpp core/bindings/engine_bindings.cpp
                    core/bindings/pii_bindings.cpp core/bindings/blocklist_bindings.cpp
                    core/bindings/onnx_bindings.cpp core/bindings/egress_bindings.cpp)
target_link_libraries(_core PRIVATE epigram_core)
if(APPLE)
  # The embedded Metal library's data markers come from an assembly file (.globl), which the visibility preset does
  # not reach: hide them at link time so _core exports only PyInit__core.
  target_link_options(_core PRIVATE "LINKER:-unexported_symbol,_ggml_metallib_*")
endif()
target_include_directories(_core PRIVATE core/src)
install(TARGETS _core LIBRARY DESTINATION epigram)

# ---------------------------------------------------------------- tests
if(EPIGRAM_BUILD_TESTS)
  file(GLOB EPIGRAM_CORE_TEST_SOURCES CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/core/tests/*.cpp")
  if(EPIGRAM_CORE_TEST_SOURCES)
    add_executable(epigram_core_tests ${EPIGRAM_CORE_TEST_SOURCES} core/fuzz/fuzz_evlog_recover.cpp
                   core/fuzz/fuzz_pii.cpp core/fuzz/fuzz_pii_stream.cpp core/fuzz/fuzz_blocklist.cpp
                   core/fuzz/fuzz_egress.cpp)
    # fuzz_pii*.cpp, fuzz_blocklist.cpp, fuzz_egress.cpp: only their epigram_fuzz_* entries are linked here
    # (fuzz_evlog_recover.cpp owns LLVMFuzzerTestOneInput).
    target_compile_definitions(epigram_core_tests PRIVATE EPIGRAM_FUZZ_NO_ENTRY)
    target_link_libraries(epigram_core_tests PRIVATE epigram_core)
    target_include_directories(epigram_core_tests PRIVATE core/src core/tests)
    target_compile_options(epigram_core_tests PRIVATE ${EPIGRAM_WARNINGS})
    # ONNX engine tests (core/tests/onnx_test.cpp): fixture models, and the ONNX Runtime library of the onnxruntime
    # wheel when it is installed for Python_EXECUTABLE (epigram[onnx]). The environment variable
    # EPIGRAM_TEST_ORT_LIBRARY overrides it at run time; with neither, the tests that need ONNX Runtime are skipped.
    execute_process(
      COMMAND "${Python_EXECUTABLE}" -I -c
        "import glob, importlib.util, os, sys; s = importlib.util.find_spec('onnxruntime'); d = os.path.join(list(s.submodule_search_locations)[0], 'capi') if s and s.submodule_search_locations else ''; c = sorted(glob.glob(os.path.join(d, 'libonnxruntime*.dylib' if sys.platform == 'darwin' else 'libonnxruntime.so*'))) if d else []; print(c[-1] if c else '', end='')"
      OUTPUT_VARIABLE EPIGRAM_TEST_ORT_LIBRARY RESULT_VARIABLE _epigram_ort_rc ERROR_QUIET)
    if(NOT _epigram_ort_rc EQUAL 0)
      set(EPIGRAM_TEST_ORT_LIBRARY "")
    endif()
    message(STATUS "epigram: ONNX Runtime library for core tests: '${EPIGRAM_TEST_ORT_LIBRARY}'")
    target_compile_definitions(epigram_core_tests PRIVATE
      EPIGRAM_TEST_ONNX_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/onnx"
      EPIGRAM_TEST_PII_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/pii"
      EPIGRAM_TEST_ORT_LIBRARY_DEFAULT="${EPIGRAM_TEST_ORT_LIBRARY}")
  endif()
  # onnx_batch_speedup budget: micro-batching measured at the C++ engine level (bench/perf_gate.py, set full).
  add_executable(epigram_onnx_bench bench/onnx_batch_bench.cpp)
  target_link_libraries(epigram_onnx_bench PRIVATE epigram_core)
  target_compile_options(epigram_onnx_bench PRIVATE ${EPIGRAM_WARNINGS})
endif()

# ---------------------------------------------------------------- fuzz (only when the compiler ships libFuzzer)
# Apple clang does not ship libclang_rt.fuzzer, so on macOS this target is usually skipped; Linux clang builds it.
# The same entry point also runs in epigram_core_tests (evlog_fuzz_recover_smoke) under ASan/UBSan.
if(EPIGRAM_BUILD_TESTS AND CMAKE_CXX_COMPILER_ID MATCHES "Clang")
  include(CheckCXXSourceCompiles)
  set(CMAKE_REQUIRED_FLAGS "-fsanitize=fuzzer")
  set(CMAKE_REQUIRED_LINK_OPTIONS "-fsanitize=fuzzer")
  check_cxx_source_compiles(
    "#include <cstddef>\n#include <cstdint>\nextern \"C\" int LLVMFuzzerTestOneInput(const uint8_t*, size_t) { return 0; }"
    EPIGRAM_HAVE_LIBFUZZER)
  unset(CMAKE_REQUIRED_FLAGS)
  unset(CMAKE_REQUIRED_LINK_OPTIONS)
  if(EPIGRAM_HAVE_LIBFUZZER)
    add_executable(fuzz_evlog_recover core/fuzz/fuzz_evlog_recover.cpp)
    target_link_libraries(fuzz_evlog_recover PRIVATE epigram_core)
    target_compile_options(fuzz_evlog_recover PRIVATE -fsanitize=fuzzer ${EPIGRAM_WARNINGS})
    target_link_options(fuzz_evlog_recover PRIVATE -fsanitize=fuzzer)
    add_executable(fuzz_pii core/fuzz/fuzz_pii.cpp)
    target_link_libraries(fuzz_pii PRIVATE epigram_core)
    target_compile_options(fuzz_pii PRIVATE -fsanitize=fuzzer ${EPIGRAM_WARNINGS})
    target_link_options(fuzz_pii PRIVATE -fsanitize=fuzzer)
    foreach(_fz fuzz_pii_stream fuzz_blocklist fuzz_egress)
      add_executable(${_fz} core/fuzz/${_fz}.cpp)
      target_include_directories(${_fz} PRIVATE core/src)
      target_link_libraries(${_fz} PRIVATE epigram_core)
      target_compile_options(${_fz} PRIVATE -fsanitize=fuzzer ${EPIGRAM_WARNINGS})
      target_link_options(${_fz} PRIVATE -fsanitize=fuzzer)
    endforeach()
  else()
    message(STATUS "epigram: -fsanitize=fuzzer not supported by this compiler; fuzz targets not built")
  endif()
endif()

# ---------------------------------------------------------------- engine benchmark (not built by default)
#   cmake --build build/dev --target epigram_engine_bench && build/dev/epigram_engine_bench <model.gguf>
add_executable(epigram_engine_bench EXCLUDE_FROM_ALL core/bench/engine_bench.cpp)
target_link_libraries(epigram_engine_bench PRIVATE epigram_core)
target_compile_options(epigram_engine_bench PRIVATE ${EPIGRAM_WARNINGS})
