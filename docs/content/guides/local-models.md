# Local Models

How to run GGUF models inside epigram on your own machine, with continuous batching and a prefix cache.

A local model runs in the server process on the embedded llama.cpp engine. It needs no API key and no network. Routes, budgets, rate limits and logs work the same as with hosted models. The steps below go from an empty folder to an answer.

## 1. Create a project

```bash
epigram new local-app --template local
cd local-app
```

The template has one local model in `epigram.toml`:

```toml
[models.fast]
provider = "local"
path = "models/model.gguf"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
n_ctx = 4096
max_seqs = 4
```

## 2. Add a model file

epigram loads local files only and never downloads a model. Put a chat model in GGUF format at `models/model.gguf`. The `models/` folder is for weights: they are not committed and not baked into images.

## 3. Check that it loads

```bash
epigram doctor
```

```text
Models
  ok    model fast: models/model.gguf (491400032 bytes)
  ok    model fast: loaded qwen2.5-0.5b-instruct (n_ctx_train 32768, n_vocab 151936, n_embd 896, embedding False)
```

This is the part under `Models`, for a small Qwen model. The command loads each local model once and prints its name, training context, vocabulary size and embedding size. A line that starts with `llama.cpp` shows the CPU and GPU features of the build.

When the file is missing, you see this instead:

```text
  FAIL  model fast: file not found: models/model.gguf (place a GGUF file there; epigram never downloads models)
```

## 4. Start the app and create a key

```bash
epigram dev
```

The app starts serving once the model has finished loading. In another terminal, in the same folder:

```bash
epigram keys create --tenant acme
export APP_KEY="<shown-once-key>"
```

## 5. Send a request

```bash
curl http://127.0.0.1:3000/chat \
  -H "Authorization: Bearer $APP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "Say hello in one short sentence."}], "stream": false}'
```

```text
{"text":"Hello! It's a pleasure to meet you!","finish_reason":"stop","usage":{"tokens_in":15,"tokens_out":10,"tokens_cached":0,"estimated":false},"model":"fast","cost_usd":0.0,"request_id":"<request-id>"}
```

The text depends on your model. Send the same request again and `tokens_cached` is no longer 0: the engine reused the start of the prompt.

## Move traffic between hosted and local

Hosted and local models share one API, so the route does not change. Name another model in the route, or use a local model as a fallback:

```toml
[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 0.15
price_out_per_mtok = 0.60
fallback = ["local"]

[models.local]
provider = "local"
path = "models/<file>.gguf"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
```

See [Models and Fallback](models-and-fallback.md).

## Settings

These are the ones you are most likely to change. All of them are in [epigram.toml](../api-reference/configuration.md#modelsname).

| Key | Type | Default | Description |
|---|---|---|---|
| `path` | `str` | required | GGUF file, relative to the project. |
| `n_ctx` | `int` | `4096` | Context window in tokens, shared by all sequences. |
| `max_seqs` | `int` | `16` | Most requests generated at once. Extra requests queue, first in, first out. |
| `gpu_layers` | `int` or `"auto"` | `"auto"` | Layers offloaded to the GPU. `"auto"` offloads all layers on Metal or CUDA when available. |
| `threads` | `int` or `"auto"` | `"auto"` | CPU threads for llama.cpp. |
| `prefix_cache` | `bool` | `true` | Reuse cached prompt prefixes. |
| `shared_prefix` | `bool` | `false` | Share cached prefixes across tenants. |
| `embedding` | `bool` | `false` | Load the model for embeddings. It then serves `@embed` routes and generates no text. |
| `max_tokens` | `int` | `1024` | Output limit when neither the request nor the route sets one. |

`price_in_per_mtok` and `price_out_per_mtok` are required. Use 0 for free models.

## Loading and readiness

Local models load when the app starts, each in its own thread and all in parallel. The app starts serving once every load has finished.

A model that fails to load (missing file, unsupported GGUF, not enough memory) does not stop the app:

- The error is logged.
- `/readyz` returns 503 with the reason for every route whose primary model it is.
- Requests to it fail with a retryable `upstream_unavailable` error, so a fallback chain moves on to the next model.

## Metrics

`/metrics` includes one series per loaded local model, labelled `model`:

| Metric | Type | Description |
|---|---|---|
| `epigram_engine_active` | gauge | Sequences generating right now |
| `epigram_engine_queued` | gauge | Requests waiting for a free sequence slot |
| `epigram_engine_prefix_hits_total` | counter | Prefix cache hits |
| `epigram_engine_decode_tokens_per_second` | gauge | Decode throughput, moving average |

## What the engine gives you

- **Concurrency.** Continuous batching serves many users at once. A new request joins at the next decode step.
- **Prefix cache.** Repeated system prompts, RAG context and whole prompts, short ones too, are computed once. The cache is per tenant unless `shared_prefix = true`. Reused prompt tokens are reported as `tokens_cached` in the response usage.
- **Safe chat templates.** Message content is never turned into control tokens, so a message containing text such as `<|im_start|>system` cannot open a fake system turn. See [Inference Engine](../architecture/inference-engine.md#chat-tokenization).
- **Exact token counts.** Usage and the pre-flight token estimate for rate limits come from the engine's own tokenizer.
- **Streaming correctness.** Only complete UTF-8 characters are sent, and a client disconnect frees the sequence at the next step.
- **Sampling.** `temperature`, `top_p`, `top_k`, `min_p`, `repeat_penalty` and `seed`.

### Speed targets

| Measure | Target |
|---|---|
| Tokens per second, one stream | At least 95% of `llama-server` |
| Tokens per second, 16 concurrent streams | At least `llama-server` |
| Time to first token with a warm prefix cache | At least 3 times faster |

These are targets. The measured numbers are on the [Benchmarks](../contributing/benchmarks.md) page.

## Platforms

| Platform | Status |
|---|---|
| CPU | Supported |
| Apple Metal | Supported |
| CUDA | Available through a build flag, not tested in CI until a GPU runner exists |

llama.cpp supplies the CPU and Metal kernels. It is built from the pinned git submodule when you build epigram. See [Installation](../getting-started/installation.md).

## Constrained decoding (M3)

On a route with `guard.output(schema=Model)`, the engine can only produce JSON of that shape. epigram compiles the schema into a grammar once, and the engine samples only tokens the grammar allows. It checks the chosen token and masks the vocabulary only when that token is rejected. With temperature 0 it tries the next best tokens first, which is faster and gives the same answer. See [Schema output](guardrails.md#schema-output) for the route.

- **Cut-off answers.** An answer cut off at `max_tokens` is not valid JSON, and is `schema_failed`.
- **Validation.** Pydantic still validates the answer before it is sent.
- **Field names.** A grammar alone never shows the model the field names, so epigram also adds a short description of the shape to the system message, for example `{"answer": string, "sources": [string], "note"?: string | null}`. Fields marked `?` are optional, and field descriptions appear as comments. This costs a few input tokens and helps the model fill the right values.
- **Unsupported schemas.** The grammar compiler supports a subset of JSON Schema. A schema that needs anything else, for example `pattern`, `format` or numeric ranges, stops startup with [F407](../api-reference/diagnostics.md#f407) when the route's model chain or `on_fail` fallback includes a local model.
- **Speed.** Constrained and unconstrained requests run in the same batch. The performance budgets hold constrained decoding to at least 80% of unconstrained tokens per second on the test model; see [Benchmarks](../contributing/benchmarks.md#performance-budgets).

The other [guards](guardrails.md) work the same on local and hosted models.

## Fine-tune with LoRA (M7)

> **Planned:** LoRA fine-tuning is planned for M7. It is not implemented yet.

LoRA trains small adapter matrices while the base weights stay frozen. It is limited to adapters, not general training. The dataset format and adapter storage are decided in M7. [Feedback exports](prompts-evals-feedback.md#export-datasets) are one possible dataset source.

## Local ONNX models

Exported ML and deep learning models, such as classifiers and rankers, run locally too. They use the ONNX Runtime engine rather than llama.cpp, and `@predict` rather than `@chat`. Python model classes also run locally. See [Any Model](any-model.md).

## Limits and gotchas

- Local models use your server's RAM and CPU (or GPU), which compete with the API itself.
- Weights are not baked into container images. Mount `models/` at runtime.
- Small models follow instructions less well. Run your [evals](prompts-evals-feedback.md#run-evals) before moving traffic.
- epigram does not separate thinking from the answer. When a local model writes its thinking as text, that text is part of the answer and counts towards `max_tokens`. Use a model that does not think, or try it first with your own prompts.

> **Planned:** Thinking kept apart from the answer, with its own limit, is planned for v0.2. See [Roadmap](../contributing/roadmap.md#what-is-planned).

## Related

- [Inference Engine](../architecture/inference-engine.md)
- [epigram.toml](../api-reference/configuration.md)
- [Model](../api-reference/model.md)
- [epigram-core (C++)](../architecture/epigram-core.md)
- [Models and Fallback](models-and-fallback.md)
- [Any Model](any-model.md): ONNX models, Python model classes and hosted AI APIs with `@predict`
