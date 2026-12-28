# Vendored ONNX Runtime C API headers

epigram-core loads ONNX Runtime at runtime with `dlopen` and needs only these headers at build time.
They are copied unmodified from `microsoft/onnxruntime` tag `v1.32.0` (commit
`fab30a46491a40f5e4c968b80e8a59acbbb91b53`), MIT license (`LICENSE`, "Copyright (c) Microsoft Corporation").

Source: `https://raw.githubusercontent.com/microsoft/onnxruntime/v1.32.0/include/onnxruntime/core/session/<file>`
(the license from the repository root).

| File | sha256 |
|---|---|
| `onnxruntime_c_api.h` | `4a8df643e1667147db6a9de16570aac452cc17fb2423984530c964363d6ff5f8` |
| `onnxruntime_ep_c_api.h` | `7ca769301114baeb8cb7e0aed901b44a0b3726079fd908daada68fb47bd33bb2` |
| `onnxruntime_error_code.h` | `5ce3b054e798eced8d14f5b86e98692fd33470463f96194ce0700a2d53dd8721` |
| `LICENSE` | `2f07c72751aed99790b8a4869cf2311df85a860b22ded05fa22803587a48922c` |

`ORT_API_VERSION` is 32. Do not trim the headers: `OrtApi` is a table of function pointers whose layout must match
the library. Only `core/src/onnx_backend.cpp` includes them, and it uses no function the header marks experimental.
To upgrade, replace all four files from one tag, update this table and the `onnxruntime` pin of `epigram[onnx]` in
`pyproject.toml`.
