# {{project_name}}

An epigram AI backend that runs fully offline on the embedded llama.cpp engine. No API keys.

## 1. Add a model

epigram never downloads models. Put a GGUF file at:

```text
models/model.gguf
```

Any chat-tuned GGUF that fits in your memory works. The file is git-ignored and is never copied into the
container image (mount `models/` at run time).

## 2. Check and run

```bash
epigram doctor       # reports a clear error if models/model.gguf is missing
epigram dev          # http://127.0.0.1:3000
epigram test         # the model test is skipped until the file exists
```

Settings live in `epigram.toml` (`n_ctx`, `max_seqs`, `gpu_layers`). Try it with:

```bash
curl -N http://127.0.0.1:3000/chat \
  -H "Authorization: Bearer <your-key>" -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "Say hello"}]}'
```

When your app imports a package of its own, add it to a `requirements.txt` here; the image installs that file.
