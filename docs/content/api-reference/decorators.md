# Route Decorators

Module-level decorators on the `post` function of a route file mark AI routes, `@cache` stacks on them, and jobs and tools live in their own convention folders.

## Overview

| Decorator | Use it for | The client gets |
|---|---|---|
| [`@chat`](#chat) | A conversation | A stream of text, or JSON with `"stream": false` |
| [`@generate`](#generate) | One prompt, one answer | A stream of text, or JSON |
| [`@embed`](#embed) | Turning text into vectors | JSON |
| [`@predict`](#predict) | Any model that is not a language model | JSON |
| [`@job`](#job) | Work that takes longer than a request | A job id at once, the result later |
| [`@tool`](#tool) | A function the model may call | Nothing directly: a route uses it in an agent run |

Put these on top of a route:

| Decorator | Adds |
|---|---|
| [`@cache`](#cache) | Stored answers for repeated requests |
| [`@guard.input`, `@guard.output`, `@guard.custom`](guard-and-cache.md) | Checks on what goes in and out |
| [`@epigram.policy`](#policy-opt-outs) | Policy opt-outs for a plain handler |

A route file is `app/routes/<path>.py`, and the decorated function must be named `post`. A handler without these decorators is a plain handler that returns JSON. See [File-based Routing](../guides/routing.md).

SSE means Server-Sent Events, a one-way text stream over HTTP. The wire format is in [Errors and HTTP](errors-and-http.md). Each handler gets its parameters by type hint, see [Services and Dependency Injection](../guides/services.md).

## `@chat`

A chat route: it takes messages and streams the answer.

```python
@chat(
    *,
    model,
    prompt=None,
    max_tokens=None,
    temperature=None,
    unsafe_public=False,       # and the other unsafe_* options
)
```

```python
# app/routes/chat/support.py
from epigram import chat, Chat, Context, stream
from app.services.kb import KnowledgeBase

@chat(model="fast", max_tokens=512)
async def post(req: Chat, ctx: Context, kb: KnowledgeBase) -> stream[str]:
    docs = await ctx.untrusted(await kb.search(req.last_user_text), source="kb")
    return ctx.model.stream([*req.messages[:-1], docs, req.messages[-1]], system="Answer from the documents.")
```

| Name | Type | Default | Description |
|---|---|---|---|
| `model` | `str` | required | Name of a model in `[models.<name>]`, see [epigram.toml](configuration.md). |
| `prompt` | `str` | `None` | Prompt version such as `support@v3`, from `prompts/`. It must name an existing version (else [F408](diagnostics.md#f408) at startup); `ctx.prompt()` returns it, the event record carries it as `prompt`, and the cache key includes it. Epigram does not add it to the model call. See [Prompts, Evals and Feedback](../guides/prompts-evals-feedback.md). |
| `max_tokens` | `int` | `None` | Output cap. If nothing sets it, the model's `max_tokens` from `epigram.toml` applies (default 1024). `max_output_tokens` in [`[policy]`](configuration.md#policy) caps it, and the request's `max_tokens` too. |
| `temperature` | `float` | `None` | Sampling temperature. |
| `unsafe_public`, `unsafe_no_limits`, `unsafe_no_budget`, `unsafe_no_timeout`, `unsafe_no_guard`, `unsafe_client_system` | `bool` | `False` | Opt this route out of one part of the policy pack or of the default guards. See [Policy opt-outs](#policy-opt-outs). |

All arguments are keyword-only.

**Request body.** The handler takes a `Chat`:

| Field | Type | Default | Description |
|---|---|---|---|
| `messages` | list of `Message` | required | At least one message. `req.last_user_text` is the text of the last user message. |
| `max_tokens` | `int` | `None` | Output cap for this request, at least 1. |
| `temperature` | `float` | `None` | From 0 to 2. |
| `stream` | `bool` | `true` | `false` returns one JSON body instead of a stream. |

**Return value.** An async iterator of `Delta` or `str`, a `Completion`, or a `str`. Epigram normalizes all of them. The annotation `-> stream[str]` marks a streamed response.

**Which value wins.** When an option is set in more than one place, `ctx.model` uses the first of these:

1. The arguments of the call.
2. The fields of the request body.
3. The arguments of the decorator.
4. The model's settings in `epigram.toml`.

## `@generate`

A route with one prompt instead of a conversation.

```python
# app/routes/summarize.py
from epigram import Context, Generate, Message, generate, stream

@generate(model="fast")
async def post(req: Generate, ctx: Context) -> stream[str]:
    return ctx.model.stream([Message(role="user", content=req.prompt)])
```

The options are those of [`@chat`](#chat), without `unsafe_client_system`: a `Generate` body has no messages.

**Request body.** `Generate` has a `prompt` (not empty), plus `max_tokens`, `temperature` and `stream` as in `Chat`.

## `@embed`

Turns texts into vectors.

```python
# app/routes/embed.py
from epigram import Context, EmbedRequest, embed

@embed(model="embedder")
async def post(req: EmbedRequest, ctx: Context):
    return await ctx.model.embed(req.input)
```

| Name | Type | Default | Description |
|---|---|---|---|
| `model` | `str` | required | Name of an embedding model in the config (`embedding = true` for a local model). |
| `unsafe_public`, `unsafe_no_limits`, `unsafe_no_budget`, `unsafe_no_timeout` | `bool` | `False` | As for `@chat`. Each input string counts as one message for `max_messages`. |

**Request body.** `EmbedRequest` has `input`: 1 to 256 strings.

**Response.** `Model.embed` returns `list[list[float]]`, see [Model](model.md). The client gets:

```json
{"embeddings": [[...]], "usage": {...}}
```

## `@predict`

A typed route over a model that is not a language model: an ONNX model, a Python model class or a hosted `protocol = "http"` API.

```python
# app/routes/classify.py
from pydantic import BaseModel

from epigram import Context, Tensor, predict


class Features(BaseModel):
    x: list[float]


class Scores(BaseModel):
    y: list[float]


@predict("clf", input=Features, output=Scores)
async def post(req: Features, ctx: Context) -> Scores:
    pred = await ctx.model.predict({"x": Tensor.of([req.x])})
    return Scores(y=pred.output["y"].tolist()[0])
```

| Name | Type | Default | Description |
|---|---|---|---|
| `model` | `str` | required | A model name from `epigram.toml`, as the first argument or as `model=`. An unknown name is [F403](diagnostics.md#f403), a language model is [F404](diagnostics.md#f404). |
| `input` | pydantic model or `File` | required | What the client sends. A pydantic model is a JSON body. `File` is a raw media body or a base64 JSON object. The handler's body parameter must have exactly this type ([F207](diagnostics.md#f207)). |
| `output` | pydantic model | required | What the handler returns. It becomes `output` in the response. |
| `max_body_bytes` | `int` | `None` | Raises the request body limit for this route. |
| `unsafe_*` | `bool` | `False` | Policy opt-outs, as on `@generate`. For `unsafe_client_system`, add `@epigram.policy`. |

**Response.** One JSON body, never a stream. `usage` holds `tokens_in`, `tokens_out`, `tokens_cached`, `estimated` and `units`:

```json
{"output": {...}, "usage": {...}, "cost_usd": 0.0, "request_id": "<request-id>"}
```

**Errors.** A wrong media type is `unsupported_media_type` (415).

`epigram generate predict <path> --model <name>` writes a route for you. See [Any Model](../guides/any-model.md).

## Plain handlers

A function named `get`, `post`, `put`, `patch` or `delete` without an AI decorator returns JSON and still gets the request context. For code-based registration use `app.add_route(path, handler, methods=[...])`, see [Epigram](epigram-app.md). A plain handler may take path parameters, `Context`, services and a Pydantic body model, and returns anything JSON-serializable or a Starlette `Response`. Plain handlers need an `api` key and run under the request timeout, like AI routes; use `@epigram.policy` to opt one out.

## Policy opt-outs

Every route runs under the secure-by-default policy pack: auth, rate limits, budgets, body size, input caps and a request timeout. The limits are set in [`[policy]`](configuration.md#policy) and [`[limits.<profile>]`](configuration.md#limitsprofile). A route turns one part off only with an explicit `unsafe_*` option.

```python
# app/routes/status.py
import epigram
from epigram import Context

@epigram.policy(unsafe_public=True)
async def get(ctx: Context):
    return {"ok": True}
```

```python
# app/routes/demo.py
from epigram import Chat, Context, chat, stream

@chat(model="fast", unsafe_public=True)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
```

| Option | Turns off | Description |
|---|---|---|
| `unsafe_public` | Auth | Callable without a key. `ctx.key` and `ctx.tenant` are `None`. All anonymous callers of the route share one rate limit and budget identity (`public:<METHOD> <path>`, limits profile `default`). Their spend is stored in `public_usage_daily` under that identity, so the budget survives a restart; it is not a key and cannot authenticate. |
| `unsafe_no_limits` | Rate limits | No request or token bucket for this route. |
| `unsafe_no_budget` | Budget checks | Spend is still recorded, so it counts against the key's budget on other routes. |
| `unsafe_no_timeout` | Request timeout | `request_timeout_s` does not apply. |
| `unsafe_no_guard` | The `[guard]` defaults | On `@chat`, `@generate` and `@predict`. Options set on a guard decorator still apply, and `ctx.untrusted` keeps its checks. See [Guardrails](../guides/guardrails.md#what-runs-by-default). |
| `unsafe_client_system` | The refusal of `system` messages in the request body | An option of `@chat`. On a plain or `@predict` handler whose body holds `Message` objects, at any depth, use `@epigram.policy`. Without it such a request is `invalid_request` (422). An `Iterable` field is read when the request arrives, so its items are checked too and the handler gets a list. Set it only when every caller of the route may write the system prompt. |

Body size and the input caps (`max_messages`, `max_input_tokens`, `max_output_tokens`) have no opt-out. Use the `unsafe_*` options on the AI decorator for AI routes and `@epigram.policy` for plain handlers. On a plain handler, `unsafe_no_limits` skips the request rate limit and the token rate limit of its `ctx.models` calls, and `unsafe_no_budget` skips their budget reservations.

Every opt-out is visible: epigram logs one warning per option at startup (file, route, option), and `epigram check` reports each as warning [F801](diagnostics.md#f801).

## `@cache`

Answers a repeated request from a store, without calling the handler or the model.

```python
# app/routes/faq.py
from epigram import Chat, Context, cache, chat, stream


@chat(model="fast")
@cache(ttl="1h")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
```

| Name | Type | Default | Description |
|---|---|---|---|
| `exact` | `bool` | `True` | Match on a hash of the request. The only mode today. |
| `ttl` | `str` or `None` | `None` | Entry lifetime such as `"30m"` or `"1h"`. `None` uses `[cache] default_ttl`. |
| `per_tenant` | `bool` | `True` | Separate entries per tenant. `False` shares them across tenants (F804). |

`@cache` works on `@chat`, `@generate` and `@predict` routes, in either order with the route decorator. On any other route kind, with `exact=False` or with an invalid value it is [F405](diagnostics.md#f405), raised when the app loads. A hit skips the handler and the model and costs nothing. See [Caching](../guides/caching.md) and [guard and cache](guard-and-cache.md#cache).

## `@job`

Background work, started with `POST /jobs/{name}`. The client gets `202` with a job id, and a webhook when the job is done.

```python
# app/jobs/embed_docs.py
from pydantic import BaseModel

from epigram import Job, job


class EmbedDocs(BaseModel):
    rows: list[str]


@job("embed-docs", concurrency=4, retries=3)
async def embed_docs(job: Job, req: EmbedDocs) -> None:
    async for chunk in job.chunks(req.rows, size=50):
        await job.ctx.models["embedder"].embed(list(chunk))
```

| Name | Type | Default | Description |
|---|---|---|---|
| `name` | `str` | required | Job name, used in `POST /jobs/{name}`. 1 to 64 letters, digits, `-` and `_`, starting with a letter or digit. |
| `concurrency` | `int` | `1` | Most runs of this job at the same time. `[jobs] workers` caps all jobs together. |
| `retries` | `int` | `0` | How often a failed run is retried (with a growing delay) before the job is `failed`. |

The handler is `async def` with two parameters: the `Job` first, then the typed payload (a pydantic model, or any type pydantic can validate). Job files are every `.py` file under `app/jobs/` whose path has no segment starting with `_` or `.`. A problem in one is [F206](diagnostics.md#f206).

`Job` members:

| Member | Description |
|---|---|
| `id`, `name`, `attempt` | The job id, its name, and the attempt number (1 for the first run). |
| `ctx` | A `Context` metered against the submitting API key and tenant. `ctx.models[...]` calls get the same limits and budgets as a route and are never served from the response cache. |
| `chunks(items, size)` | Async iterator over slices of `items`. A checkpoint is saved after each finished chunk, so a killed or drained job resumes at the first unfinished chunk. Pass the same items in the same order on every attempt. |
| `progress(done, total=None)` | Record progress (absolute counts). |
| `checkpoint` | The last saved checkpoint (a dict) from an earlier attempt, or `None`. |
| `await save(checkpoint)` | Store a JSON-serializable dict with the current progress. |

The jobs and webhooks in full: [Jobs and Batch](../guides/jobs-and-batch.md).

## `@tool`

A function the model may ask for during an agent run.

```python
@tool(
    *,
    writes,
    timeout="10s",
)
```

```python
# app/tools/orders.py
from app.services.orders import Orders
from epigram import Context, tool


@tool(writes=False, timeout="5s")
async def find_order(order_id: str, ctx: Context, orders: Orders) -> dict:
    """Look up one order. Use it when the user asks where an order is."""
    return await orders.find(ctx.tenant.name, order_id) or {"error": "no order with this number"}
```

| Name | Type | Default | Description |
|---|---|---|---|
| `writes` | `bool` | required | Whether the tool changes data. Each call of a tool with `True` waits for a person's approval. |
| `timeout` | `str` | `"10s"` | The longest one call may take: a duration such as `"10s"` or `"2m"`. |

**The function:**

- It is an `async def` in a `.py` file under `app/tools/`. A path with a segment that starts with `_` or `.` is skipped. One file can hold several tools.
- Its name is the tool name: 1 to 64 letters, digits and `_`, used once in the app.
- Its docstring is what the model reads. It is required.
- The model fills in the parameters. Each needs a type that pydantic can describe. Describe one with `Annotated[str, Field(description="...")]`. One with a default value may be left out.
- `Context`, `Config`, ports and `@service` classes are injected, and the model never sees them.
- A returned `str` goes to the model as it is. Any other value is sent as JSON.

**Arguments are checked** before the tool runs, without conversion: the text `"7"` is not accepted for an `int`. An unknown argument is refused.

**Errors.** A problem in a tool file stops startup with [F215](diagnostics.md#f215).

A route uses tools with [`ctx.model.run`](model.md#run). See [Tools and Agents](../guides/tools-and-agents.md).

## Related

- [File-based Routing](../guides/routing.md)
- [Routes and Streaming](../guides/routes-and-streaming.md)
- [Epigram](epigram-app.md)
- [Any Model](../guides/any-model.md)
