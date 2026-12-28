# Model

`Model` is one client for hosted and local models; every provider is normalized to the same events and results.

## Overview

| Method | Use it for | Returns |
|---|---|---|
| [`complete`](#complete) | A whole answer at once | `Completion` |
| [`stream`](#stream) | An answer piece by piece | An iterator of `Delta` |
| [`run`](#run) | An answer that may need tools | A run, returned from the handler |
| [`embed`](#embed) | Turning texts into vectors | `list[list[float]]` |
| [`predict`](#predict) | A model that is not a language model | `Prediction` |
| [`estimate_tokens`](#estimatetokens) | The size of an input before a call | `int` |

| Type | What it is |
|---|---|
| [`Message`](#message) | One message of a conversation |
| [`Completion`](#completion) | A whole answer |
| [`Delta`](#delta) | One streamed event |
| [`Usage`](#usage) | Token and unit counts of a call |
| [`Prediction`](#prediction) | The result of `predict` |
| [`Tensor`](#tensor) | Numbers for an ONNX model |
| [`File`](#file) | A media input |

## Getting a model

You never create a model. A handler gets it from its [context](context.md):

- `ctx.model` is the route's model.
- `ctx.models["name"]` is any model configured in [epigram.toml](configuration.md#modelsname).

Both carry budgets, fallback and cancel handling. The API is the same for hosted, local and mock models. Tests replace a model with a scripted one through the `mock_model` fixture, see [Testing](../contributing/testing.md).

| Method | `ctx.model` | `ctx.models[name]` |
|---|---|---|
| `complete`, `stream`, `embed` | On `@chat`, `@generate` and `@embed` routes | Yes |
| `run` | On `@chat` and `@generate` routes | No |
| `predict` | On `@predict` routes | Yes |
| `estimate_tokens` | No | Yes |

## complete

Waits for the whole answer.

```python
await m.complete(
    messages,
    **options,
) -> Completion
```

```python
result = await ctx.model.complete(req.messages, max_tokens=200)
print(result.text, result.cost_usd)
```

| Name | Type | Default | Description |
|---|---|---|---|
| `messages` | list of `Message` | required | The conversation. |
| `**options` | | none | See [Options](#options). |

**Returns** a [`Completion`](#completion).

**Errors.** See [Fallback and errors](#fallback-and-errors).

## stream

Yields the answer as it arrives.

```python
m.stream(
    messages,
    **options,
) -> AsyncIterator[Delta]
```

```python
async for delta in ctx.model.stream(req.messages):
    print(delta.text, end="")
```

It takes the same parameters as [`complete`](#complete). A chat route can return the iterator as it is, with the annotation `-> stream[str]`, where `stream` is imported from `epigram`.

**Returns** an async iterator of [`Delta`](#delta). Nothing runs before the first read.

**Errors.** As for `complete`. The model is called on the first read, so its errors are raised there and not by the call to `stream`.

## run

Lets the model use tools until it answers. Return the result from the handler: it streams like [`stream`](#stream).

```python
ctx.model.run(
    messages,
    *,
    tools,
    max_steps=8,
    max_cost_usd=None,
    **options,
)
```

```python
return ctx.model.run(req.messages, tools=["find_order"], max_steps=5, max_cost_usd=0.05)
```

| Name | Type | Default | Description |
|---|---|---|---|
| `messages` | list of `Message` | required | The conversation. |
| `tools` | list of `str` | required | Names of tools in `app/tools/`. The run may use these and no others. |
| `max_steps` | `int` | `8` | Most model calls of the run. |
| `max_cost_usd` | `float` | `None` | The run stops before the first step that starts at or above this cost. The key's budget applies in any case. |
| `**options` | | none | See [Options](#options). They hold for each step. |

**Returns** an object to return from the handler. Nothing runs before it is read. The response then has the header `X-Epigram-Run-Id`, and a `run` field with the id and the state, see [Agent runs](errors-and-http.md#agent-runs).

**Approval.** A call of a tool with `writes=True` does not run until a person approves it. The request then ends with the state `waiting_approval`.

**Errors.**

- `ValueError` for an empty `tools`, a name that is not in `app/tools/`, or a limit that is not valid.
- `RuntimeError` on a route with an output `schema`, a custom output guard or moderation that blocks, on an `unsafe_public` route, and on `@embed` routes.
- `NotImplementedError` when a model cannot call tools.

A client gets these as `internal` (500). See [Tools and Agents](../guides/tools-and-agents.md).

## embed

Turns texts into vectors.

```python
await m.embed(
    texts,
) -> list[list[float]]
```

```python
vectors = await ctx.models["embedder"].embed(["first text", "second text"])
```

| Name | Type | Default | Description |
|---|---|---|---|
| `texts` | list of `str` | required | The texts. A local model needs `embedding = true` in [epigram.toml](configuration.md#local-models). |

**Returns** one vector per text, in the same order. They are plain lists, so NumPy is not needed.

**Errors.** `NotImplementedError` for a model without embeddings, such as an Anthropic model.

## predict

Sends one item through a model that is not a language model: `onnx`, `python` or a provider with `protocol = "http"`.

```python
await m.predict(
    inputs,
) -> Prediction
```

```python
pred = await ctx.model.predict({"x": Tensor.of([[0.5, -1.0]])})
scores = pred.output["y"].tolist()
```

What to pass and what you get back depends on the model:

| Model | `inputs` | `Prediction.output` |
|---|---|---|
| ONNX | A dict of input name to [`Tensor`](#tensor), or a single value for a model with one input | A dict of output name to `Tensor` |
| Python | Any value that pickle can handle | What the class returns |
| HTTP API | A dict, sent as JSON, or a [`File`](#file) | The response JSON |

`predict` takes no options yet.

**Returns** a [`Prediction`](#prediction).

**Errors.** `NotImplementedError` ([F404](diagnostics.md#f404)) for a language model. See [Any Model](../guides/any-model.md).

## estimate_tokens

Estimates the tokens of a conversation without calling the model.

```python
m.estimate_tokens(
    messages,
) -> int
```

```python
size = ctx.models["fast"].estimate_tokens(req.messages)
```

**Returns** an estimate from the model's `chars_per_token`. A local model that is loaded counts exactly.

## Options

Options of `complete`, `stream` and `run`, passed by keyword. Any other option raises `TypeError`.

**For every language model**

| Name | Type | Description |
|---|---|---|
| `max_tokens` | `int` | Output cap. `max_output_tokens` in [`[policy]`](configuration.md#policy) caps it too. |
| `temperature` | `float` | Sampling temperature. |
| `system` | `str` | A system prompt, added in front of the messages. |
| `stop` | `str` or list of `str` | Texts that end the answer. |

**For local models only.** Hosted models accept these and ignore them, so a fallback chain can mix both.

| Name | Type | Description |
|---|---|---|
| `top_p`, `min_p`, `repeat_penalty` | `float` | Sampling settings. |
| `top_k`, `seed` | `int` | Sampling settings. |
| `prefix_scope` | `str` | Which calls share cached prompt prefixes. epigram sets it to the tenant, so you rarely need it. |

**Which value wins.** When `max_tokens` or `temperature` is set in more than one place, `ctx.model` uses the first of these:

1. The arguments of the call.
2. The fields of the request body.
3. The arguments of the decorator.
4. The model's settings in `epigram.toml`.

`ctx.models[name]` uses only the first and the last.

## Message

One message of a conversation.

```python
Message(role="user", content="Hello")
```

| Field | Type | Default | Description |
|---|---|---|---|
| `role` | `"system"`, `"user"` or `"assistant"` | required | Who wrote it. |
| `content` | `str` | required | The text. |

## Completion

A whole answer.

| Field | Type | Description |
|---|---|---|
| `text` | `str` | The answer. |
| `finish_reason` | `FinishReason` | Why it ended: `"stop"`, `"length"`, `"content_filter"` or `"error"`. |
| `usage` | [`Usage`](#usage) | Token counts. |
| `model` | `str` | Name of the model that answered. After a fallback, this is the fallback model. |
| `cost_usd` | `float` | Cost of the call. |

## Delta

One streamed event.

| Field | Type | Default | Description |
|---|---|---|---|
| `text` | `str` | `""` | The next piece of text. |
| `finish_reason` | `FinishReason` or `None` | `None` | Why the answer ended, with the same values as in [`Completion`](#completion). |
| `usage` | [`Usage`](#usage) or `None` | `None` | Set on the last delta only. |

## Usage

Token and unit counts of a call.

| Field | Type | Default | Description |
|---|---|---|---|
| `tokens_in` | `int` | required | All input tokens, cached ones included, for every provider. |
| `tokens_out` | `int` | required | Output tokens. |
| `estimated` | `bool` | `False` | True when the provider gave no usage, so the counts are estimates. |
| `tokens_cached` | `int` | `0` | The part of `tokens_in` read from a cache: the provider's prompt cache, or the local prefix cache. |
| `units` | `float` | `0.0` | Billable units, for a model that is priced per unit. |
| `tokens_cache_write` | `int` | `0` | The part of `tokens_in` written to the provider's prompt cache. |

**Anthropic** reports cache reads and writes apart from its input count. epigram adds them to `tokens_in`.

**What one unit is:** an input row for ONNX, one call for Python, and the value of `units_field` in the response for an HTTP API.

## Prediction

The result of `predict`.

| Field | Type | Description |
|---|---|---|
| `output` | depends on the model | The result, see [`predict`](#predict). |
| `usage` | [`Usage`](#usage) | Counts of the call, with `units`. |
| `model` | `str` | Name of the model that served it. |
| `cost_usd` | `float` | Cost of the call. |

## Tensor

A dense tensor that needs no NumPy. Build one with `Tensor.of`:

```python
Tensor.of(
    values,
    dtype="float32",
    shape=None,
) -> Tensor
```

```python
from epigram import Tensor

t = Tensor.of([[0.5, -1.0], [0.25, 2.0]])
t.shape      # (2, 2)
t.tolist()   # [[0.5, -1.0], [0.25, 2.0]]
```

| Name | Type | Default | Description |
|---|---|---|---|
| `values` | see description | required | Nested lists, `bytes` (little-endian), `array.array` or a NumPy array. |
| `dtype` | `str` | `"float32"` | `"float32"`, `"int64"`, `"int32"` or `"bool"`. |
| `shape` | tuple of `int` | `None` | The shape. `None` takes it from the values. |

Members of a `Tensor`:

| Member | Type | Description |
|---|---|---|
| `data` | `bytes` | The values, little-endian. |
| `shape` | tuple of `int` | Size of each dimension. |
| `dtype` | `str` | One of the four types above. |
| `tolist()` | `list` | The values as nested lists. |

**Errors.** `ValueError` when rows differ in length, the values do not fit the shape or the type, or the `dtype` is not supported.

## File

A media input, such as an image or an audio file.

```python
from epigram import File

scan = File(data=image_bytes, media_type="image/png", name="scan.png")
```

| Member | Type | Default | Description |
|---|---|---|---|
| `data` | `bytes` | required | The raw bytes. |
| `media_type` | `str` | required | For example `image/png`. |
| `name` | `str` or `None` | `None` | A file name. |
| `size` | `int` | from `data` | Number of bytes. |
| `sha256` | `str` | from `data` | SHA-256 of the bytes. |

Records keep only its media type without parameters, its size and its SHA-256. How a client sends a file is in [Files and media](../guides/any-model.md#files-and-media).

## Cost

Usage comes from the provider's response, or from the engine for a local model. If a provider reports none, epigram uses the estimate and sets `estimated = True`.

| Model | Cost of a call |
|---|---|
| Language model | Tokens times `price_in_per_mtok` and `price_out_per_mtok` |
| Cached input tokens | `price_cache_read_per_mtok` and `price_cache_write_per_mtok` when set, else the input price, never zero |
| Other model, per call | `price_per_call` |
| Other model, per unit | `price_per_unit` times `usage.units` |

You set the [prices](configuration.md#prices) yourself. epigram ships no price table.

## Fallback and errors

If [`fallback`](configuration.md#modelsname) lists other models, epigram tries them in order when the first one fails.

- **When it applies.** Only before the first token is sent, and only to failures that can be retried: timeouts, 5xx, 429 and dropped connections.
- **When it stops.** Another failure, such as a bad key, ends the chain.
- **What the client gets** when all fail: `upstream_unavailable` (503), or `timeout` (504) when the last failure was a timeout. See [Errors and HTTP](errors-and-http.md#model-and-server).

A disconnect of the client stops a local model at the next step. See [Inference Engine](../architecture/inference-engine.md).

## Related

- [Request Context](context.md)
- [Models and Fallback](../guides/models-and-fallback.md)
- [Local Models](../guides/local-models.md)
- [guard and cache](guard-and-cache.md#guardoutput): structured output with `schema=`
- [Any Model](../guides/any-model.md)
- [Tools and Agents](../guides/tools-and-agents.md)
