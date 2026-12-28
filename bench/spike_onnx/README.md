# ONNX Runtime spike

Throwaway spike for the ONNX engine design: load ONNX Runtime with `dlopen` through its C API, from the library shipped in
the `onnxruntime` wheel.

Not part of `make bench` (that target only runs `bench/*.py`). Nothing here touches the repo `.venv`.

## Files

| File | What |
|---|---|
| `requirements.in`, `requirements.txt` | Pinned spike dependencies; `requirements.txt` carries sha256 hashes (uv pip compile) |
| `fetch_headers.sh` | Downloads the ORT v1.32.0 C API headers and MIT license into `include/`, checks sha256 |
| `make_fixture.py` | Builds `build/tiny_mlp.onnx` (MatMul, Add, Relu, MatMul, Add; fixed weights) and reference outputs |
| `spike.c` | `dlopen` the library, `OrtGetApiBase()->GetApi(ORT_API_VERSION)`, CPU session, batch 1/8/32, timings, RSS |
| `build.sh` | Builds `build/spike` and `build/libspike.dylib` with the system clang |
| `coexist.py` | Runs `libspike.dylib` inside a Python process that has already imported `onnxruntime` |

## Run

```sh
cd bench/spike_onnx
uv venv --python 3.14 .venv-spike
uv pip install --python .venv-spike/bin/python pip
.venv-spike/bin/python -m pip download --require-hashes --no-deps --only-binary=:all: -r requirements.txt -d wheels
.venv-spike/bin/python -m pip install --require-hashes --no-index --find-links wheels -r requirements.txt
./fetch_headers.sh
.venv-spike/bin/python -I make_fixture.py build
./build.sh
build/spike .venv-spike/lib/python3.14/site-packages/onnxruntime/capi/libonnxruntime.1.32.0.dylib \
  build/tiny_mlp.onnx build 1 5000
.venv-spike/bin/python -I coexist.py
```

`.venv-spike/`, `wheels/`, `build/` and the fetched headers are gitignored.
