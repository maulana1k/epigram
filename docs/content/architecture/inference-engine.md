# Inference Engine

How epigram runs local models: llama.cpp for the math, epigram's own scheduler, prefix cache and streaming on top.

The engine is milestone M2. It lives in `epigram-core` (see [epigram-core (C++)](epigram-core.md)) and is used through the same `Model` API as hosted providers. Config keys are in [Local Models](../guides/local-models.md).

## Why embed llama.cpp

llama.cpp already has fast CPU and Apple Metal kernels for GGUF models, so epigram does not write its own matmul and attention kernels for now. epigram's own work is in the parts around the math: scheduling for app traffic, prefix caching, streaming into Python and constrained decoding.

### Backend isolation

- llama.cpp is vendored as a git submodule pinned to one commit and built from source, then linked into `epigram._core`. The pinned tag and commit, and the upgrade procedure, are recorded in `third_party/README.md`.
- Models are GGUF files. CPU and Apple Metal work. CUDA is available through a build flag but is not tested in CI until a GPU runner exists.
- Every llama.cpp call lives in one file, `llama_backend.cpp`. Upgrading the pinned commit touches that file only. A llama.cpp failure becomes the `Backend` status (-9).
- The scheduler talks to a small private interface (`BackendLike`), not to llama.cpp. Tests plug in a deterministic fake backend, so the scheduler is stress-tested under TSan without a model.
- llama.cpp and ggml log output goes through an epigram callback that is silent by default. Set `EPIGRAM_LLAMA_LOG=1` to print it to stderr.

### KV cache layout

The KV cache (the stored attention state of past tokens) is one pool of `n_ctx` cells shared by all sequences. One request may use up to `n_ctx` tokens (prompt plus `max_tokens`); concurrent requests share the pool. Copying a cached prefix into a sequence only tags the existing cells with the new sequence, so it costs no extra memory.

When the pool is full, the scheduler makes room in this order:

1. It drops cached prefixes, one at a time.
2. It lets sequences that are still reading their prompt wait for running ones to finish.
3. Only then does it fail the most recently admitted sequence with an error.

## Components

```text
 request ──▶ tokenize ──▶ prefix cache lookup ──▶ admit to scheduler
                                                      │
        ┌─────────────────────────────────────────────┘
        ▼
   scheduler thread (one per model)
     build batch ─▶ decode once ─▶ sample per sequence ─▶ UTF-8 filter ─▶ ring (one per stream)
                                                                                   │
                                          notifier (self-pipe) ◀───────────────────┘
                                                │
                                      Python event loop (add_reader) ─▶ SSE
```

## Chat tokenization

Chat templates mark turns with control tokens, such as `<|im_start|>` and `<|im_end|>` in ChatML models. If the whole templated prompt were tokenized with control-token parsing, the text `<|im_start|>system` in a user message would turn into real control tokens and could open a fake system turn. The engine keeps message text from becoming control tokens:

1. The chat template is rendered with a unique placeholder in place of each message's content. The placeholder contains a random 64-bit value generated per request, so message content cannot forge one.
2. The rendered text is split at the placeholders. Each placeholder must appear exactly once, otherwise the request is refused with `Invalid`.
3. Template pieces are tokenized with control-token parsing, so the template's own markers become control tokens. Message content is tokenized without it, so marker text inside a message stays plain text.
4. The token sequences are joined in order and submitted. The prefix cache works on these tokens as before.

**Raw prompts** (`@generate`) are tokenized without control-token parsing as well. The engine's `submit_chat()` and `count_chat_tokens()` use the safe chat path; `submit()` and `count_tokens()` take raw prompts.

**Counting once.** A chat request is counted before it runs, for the input limit and the budget. The engine keeps the tokens of the last 8 counted chats, so submitting the same messages does not tokenize them a second time. The messages are compared in full: a request that a guard changed in between is tokenized again.

## Scheduler: continuous batching

Continuous batching means requests join and leave a running batch at every decode step, instead of waiting for a whole batch to finish. There is one scheduler thread per loaded model. Each step:

1. **Admit.** Move queued requests into free slots, up to `max_seqs` (default 16). Extra requests wait in a FIFO queue. When more than 4 times `max_seqs` requests are queued, new ones are refused with `Full`.
2. **Build the batch.** Add the last sampled token of every generating sequence. Then add up to 512 prompt tokens for each sequence that is still reading its prompt, so a long prompt does not stall the others. One batch holds at most the context's batch size (2,048 tokens).
3. **Decode once.** One llama.cpp call processes the whole batch. If it fails, every sequence in that batch ends with an error and the scheduler keeps running.
4. **Sample.** For each sequence with fresh logits, pick the next token with its [sampling settings](#sampling).
5. **Emit.** Turn tokens into text, keep only complete UTF-8 code points (see below), check stop strings and `max_tokens`, and push the text into that stream's ring.
6. **Retire.** Sequences that hit an end-of-generation token, a stop string or `max_tokens`, or were cancelled, leave immediately and free their KV cells.
7. **Signal.** If anything was pushed, mark those streams ready and write one byte to the notifier pipe. With no work, the thread sleeps on a condition variable.

New requests join at the next step. A finished sequence never holds up the others.

A request is refused with `Invalid` when its prompt is empty or prompt tokens plus `max_tokens` exceed `n_ctx`.

### Sampling

The settings are temperature, top_p, top_k, min_p, repeat_penalty and seed. Temperature 0 means greedy: the token with the highest score, the lowest token id on a tie. Without a repeat penalty, epigram reads it straight from the scores, also when a grammar limits the output (see [Grammar-constrained decoding](epigram-core.md#grammar-constrained-decoding)). All other settings go through llama.cpp's samplers.

### Stop strings

Stop strings are matched on the decoded text, not on tokens, so a stop string split across tokens is still found. Text that could be the start of a stop string is held back until it either completes the stop string (the text before it is sent and the stream ends with finish reason `stop`) or stops matching.

### Stream frames

Each stream's ring carries `Text` frames (complete UTF-8), then exactly one terminal frame:

| Frame | Payload |
|---|---|
| `Text` | Generated text |
| `Done` | JSON: `finish` (`stop`, `length` or `cancelled`), `tokens_in`, `tokens_out`, `tokens_cached`, `queue_ms`, `ttft_ms`, `total_ms`, `error` |
| `Error` | Error message |

### Backpressure

When a stream's ring is full (a slow reader), the scheduler keeps that stream's text in a per-stream overflow buffer and retries at the next step. The sequence keeps generating and other streams are not affected.

### Determinism

Greedy decoding of one request alone, with nothing cached, is deterministic. Two things can change the text, because llama.cpp picks different matrix kernels for different batch sizes:

- **A batch.** A batched greedy stream can flip a near-tie (two tokens whose scores differ by a few thousandths) and continue differently from the same request run alone.
- **A cached prefix.** The rest of the prompt is then computed in a smaller batch. A repeated prompt, short ones included, can flip a near-tie that the first run did not.

Set `prefix_cache = false` on a model when a request that runs alone must always give the same text. The engine tests accept a divergence only at a near-tie, and none for single requests without the cache.

## Prefix cache

Many requests share a start: the same system prompt, or the same retrieved context. Computing it again wastes time before the first token.

### What a hit is

A hit is the longest common start of the new prompt and a cached prompt of the same tenant, compared token by token. It can end anywhere:

- An exact repeat reuses the whole prompt.
- A prompt with the same system prompt but another question reuses the whole system prompt.

This is what `llama-server` does with `cache_prompt`. The last prompt token is always decoded again, so the first sampled token has fresh scores. Cached prompt tokens show up as `tokens_cached` in `Usage`.

### Storage

Cached prefixes are held in KV-cache sequence slots of their own, numbered after the `max_seqs` active slots (`prefix_slots`, default 32). On a hit, epigram tags the cached cells with the new sequence, so only the rest of the prompt is decoded.

- More slots take no more KV memory, because cached prefixes live in the same pool as running requests. Each slot adds about 0.6 MB to llama.cpp's output buffer with a vocabulary of 150,000 tokens.
- llama.cpp has 256 sequences in total, so a `max_seqs` above 224 leaves fewer slots, but at least 8.

### Filling

When a sequence finishes (not after an error), its prompt is offered to the cache. A prompt that is the start of a cached prompt adds nothing. Otherwise the whole prompt goes into the first of these that exists:

1. The slot it continues: the prompt starts with all of that slot's whole blocks, or with all of its tokens when that slot's prompt is shorter than a block.
2. A free slot.
3. The least recently used slot.

**Short prompts.** Every prompt is cached, also one that is shorter than a block of 64 tokens (decision A30). Short prompts are cheap to compute again, so together they hold at most half of the slots: many of them never push out all the long system prompts. Once they hold half, a short prompt takes the slot of the least recently used short prompt.

### Eviction

Least recently used first. Running requests always win: when the shared KV pool has no room for a batch, cached prefixes are dropped one at a time until the batch fits, before any request waits or fails.

### Tenant scope

Every slot stores the tenant id, and only a request with the same tenant id is compared with it. By default one tenant can never hit another tenant's cached prefix, not even a few tokens of a short prompt (decision ADR-006). Tenant ids and tokens are compared in full, not by a hash, so there are no collisions.

Setting `shared_prefix = true` on a model gives all tenants one scope, for app-wide system prompts. Use it only when the prefix holds no tenant data.

### Expected effect

Faster time to first token for repeated system prompts and RAG context. The target is at least 3 times faster warm than cold for a 1,500-token system prompt.

## Streaming into Python: the self-pipe notifier

The rule is that **C++ never calls Python**. A callback from an engine thread would need the GIL and could stall the loop or deadlock.

Instead:

1. Each stream has a lock-free ring. The scheduler thread writes text frames into it.
2. Each engine has one self-pipe. When a ring becomes ready, the scheduler writes a byte to the pipe. Extra writes are coalesced.
3. Python has registered the pipe's read end with `loop.add_reader`. When the loop wakes, Python calls `take_ready()`, which drains the pipe and returns the ready streams.
4. Python reads every ready stream's ring until it is empty (`Stream.read_all()`) and wakes the matching async iterators.

Python never drains the pipe itself; doing so could lose a wakeup.

No polling, and no per-token Python work on engine threads. One wakeup can serve many streams.

### Python side

`epigram.models.local` wraps the engine:

- `EngineHandle`, one per loaded model, owns the engine and its `add_reader` registration, and keeps the open streams by id. Frames for a stream nobody reads any more are ignored.
- `LocalModel` implements the same `Model` API as hosted adapters. `stream()` submits the chat through `submit_chat()` (see [Chat tokenization](#chat-tokenization)) and yields one `Delta` per text frame.
- Model load (`Engine.load`), embedding batches, tokenization and engine shutdown release the GIL. Shutdown runs in a worker thread, because stopping the engine joins its scheduler thread.

How a `LocalModel` stream ends:

| Cause | Result |
|---|---|
| Finished | A last `Delta` with the finish reason and `Usage` (`tokens_in`, `tokens_out`, `tokens_cached`, counted by the engine) |
| `cancelled` | No final delta |
| Engine error | `UpstreamError` that is not retried |
| Full engine queue | `UpstreamError` that can be retried, so a fallback chain moves on |

Measured on an Apple M5 with Qwen2.5 0.5B Instruct Q4_K_M: during a 256-token generation, a 1 ms asyncio ticker was never more than 0.2 ms late (test `test_no_event_loop_blocking`, limit 5 ms).

## UTF-8 boundary handling

A token can end in the middle of a multi-byte character: an emoji or a Chinese character can span several tokens. Sending half a character breaks JSON and SSE clients. So every text frame is valid UTF-8:

- The engine buffers incomplete bytes (at most 3), emits only complete code points and carries the remainder to the next token.
- Bytes that can never form a valid character are replaced by the Unicode replacement character (U+FFFD) right away.
- An incomplete character left at the end of a sequence is replaced by one U+FFFD.

## Cancellation

When the client disconnects:

1. The response's async generator is closed.
2. `LocalModel` sets the cancel flag for that stream (`Stream.cancel()`). Dropping a stream object alone does not cancel it.
3. The scheduler, which checks cancellation every step, removes the sequence and frees its KV cells.
4. The stream ends with a `Done` frame whose finish is `cancelled`.

The hosted path stops the upstream request in the same way. See [Request Lifecycle](request-lifecycle.md).

## Embeddings

Models loaded with `embedding = true` serve `@embed` routes. Embedding batches run on the scheduler thread, return one pooled, L2-normalized vector per input and release the GIL. An embedding engine does not generate text.

## Performance targets

Measured by `bench/compare_llama_server.py` on the same GGUF model and the same machine. They are acceptance criteria for M2. Findings are recorded even when a target is missed.

| Scenario | Target |
|---|---|
| Single stream decode tokens/s | At least 95% of `llama-server` |
| Aggregate tokens/s, 16 concurrent streams | At least `llama-server` |
| Time to first token, repeated 1,500-token system prompt | At least 3 times faster warm than cold |
| Gateway overhead (mock provider, 100 concurrent streams) | p99 under 2 ms added |

### Engine measurement

`core/bench/engine_bench.cpp` (CMake target `epigram_engine_bench`, not built by default) measures the C++ engine alone, without Python or HTTP. It is not the `llama-server` comparison above.

```bash
cmake --build build/dev --target epigram_engine_bench
build/dev/epigram_engine_bench <path-to-model.gguf> 3
```

Measured on 2026-12-27 on an Apple M5 with 16 GiB on battery, Metal, Qwen2.5 0.5B Instruct Q4_K_M, greedy, `n_ctx` 8192, median of 3 runs:

| Scenario | Result |
|---|---|
| Single-stream decode, 256 tokens | 233.2 tokens/s |
| 16 concurrent streams, 128 tokens each | 1,689.6 tokens/s aggregate |
| Time to first token, 1,493-token prompt, cold | 165.6 ms |
| Time to first token, same prompt, warm prefix cache (1,492 of 1,493 tokens reused) | 5.1 ms (32.4 times faster) |

## Related

- [epigram-core (C++)](epigram-core.md)
- [Local Models](../guides/local-models.md)
- [Roadmap](../contributing/roadmap.md)
- [Decision Records](../contributing/decisions.md)
