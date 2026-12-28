#!/bin/sh
# Fetch the ONNX Runtime C API headers for the pinned version into include/ and verify sha256.
# Not committed: the three headers total about 606 KB. Source: microsoft/onnxruntime tag v1.32.0
# (commit fab30a46491a40f5e4c968b80e8a59acbbb91b53), MIT license.
set -eu
cd "$(dirname "$0")"
TAG=v1.32.0
BASE=https://raw.githubusercontent.com/microsoft/onnxruntime/$TAG
mkdir -p include
fetch() { curl -sfSL "$BASE/$1" -o "include/$2"; }
fetch include/onnxruntime/core/session/onnxruntime_c_api.h onnxruntime_c_api.h
fetch include/onnxruntime/core/session/onnxruntime_ep_c_api.h onnxruntime_ep_c_api.h
fetch include/onnxruntime/core/session/onnxruntime_error_code.h onnxruntime_error_code.h
fetch LICENSE LICENSE-onnxruntime
cd include
shasum -a 256 -c <<'SUMS'
4a8df643e1667147db6a9de16570aac452cc17fb2423984530c964363d6ff5f8  onnxruntime_c_api.h
7ca769301114baeb8cb7e0aed901b44a0b3726079fd908daada68fb47bd33bb2  onnxruntime_ep_c_api.h
5ce3b054e798eced8d14f5b86e98692fd33470463f96194ce0700a2d53dd8721  onnxruntime_error_code.h
2f07c72751aed99790b8a4869cf2311df85a860b22ded05fa22803587a48922c  LICENSE-onnxruntime
SUMS
