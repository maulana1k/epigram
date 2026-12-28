# Grammar sampler spike

Throwaway spike for constrained decoding on the local engine: llama.cpp's GBNF grammar sampler inside a batched
decode loop, its per-token cost, and its interaction with prefix-cache KV sharing. The budget that came out
of it is `grammar_decode_ratio` in `bench/budgets.toml`.

| File | What |
|---|---|
| `schema.json` | The JSON Schema the grammar was derived from (by hand) |
| `spike.cpp` | Standalone C++ program against the vendored llama.cpp, same calls as `core/src/llama_backend.cpp` |
| `check.py` | Validates every output in `outputs.jsonl` against the schema (stdlib only) |
| `CMakeLists.txt`, `run.sh` | Build llama.cpp (Metal) and the spike into `build/` (gitignored), run, check |

```bash
bench/spike_grammar/run.sh <path-to-model.gguf>
```

The spike was run with `qwen2.5-0.5b-instruct-q4_k_m.gguf`. It is not part of `make bench`.
