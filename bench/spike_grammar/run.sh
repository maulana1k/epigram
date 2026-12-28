#!/usr/bin/env bash
# Build and run the grammar spike. Usage: bench/spike_grammar/run.sh <model.gguf>
# Needs third_party/llama.cpp checked out. Build outputs go to bench/spike_grammar/build/ (gitignored).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
model="${1:?usage: run.sh <model.gguf>}"
cmake -S "$here" -B "$here/build" >/dev/null
cmake --build "$here/build" --target spike_grammar -j 10 >/dev/null
mkdir -p "$here/build/out"
"$here/build/spike_grammar" "$model" "$here/build/out"
python3 -I "$here/check.py" "$here/build/out/outputs.jsonl"
