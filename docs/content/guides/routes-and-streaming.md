# Routes and Streaming

Write an AI endpoint, stream its answer to a client, and handle what can go wrong on the way.

## A streaming chat route

```python
# app/routes/chat/support.py
from epigram import chat, Chat, Context, stream

@chat(model="fast", max_tokens=512)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
```

The file serves `POST /chat/support` ([File-based Routing](routing.md)). The decorator picks the model and its options. The handler gets the checked request body and `ctx`, the request context.

Call it while `epigram dev` runs:

```bash
curl -N http://127.0.0.1:3000/chat/support \
  -H "Authorization: Bearer $(cat epigram-data/dev-key.txt)" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "Where is my order?"}]}'
```

```text
event: delta
data: {"text":"Hello"}

event: delta
data: {"text":" from"}

event: delta
data: {"text":" mock"}

event: done
data: {"finish_reason":"stop","usage":{"tokens_in":5,"tokens_out":3,"tokens_cached":0,"estimated":false},"cost_usd":0.0,"request_id":"<request-id>"}
```

This is SSE (server-sent events): one HTTP response that carries events one after the other. The format is the same for every provider and for local models, so your handler and your clients do not change when you change the model.

For one JSON answer, the client adds `"stream": false` to the body. The route stays the same.

Every AI route checks the API key, rate limits and the budget, picks the model, and records the cost and a log entry. A route turns a part off only with an `unsafe_*` option, which `epigram check` reports. See [Policy opt-outs](../api-reference/decorators.md#policy-opt-outs).

## Pick a route type

| Decorator | Body | Answer |
|---|---|---|
| `@chat` | `Chat`: a list of messages | Stream or JSON |
| `@generate` | `Generate`: one prompt | Stream or JSON |
| `@embed` | `EmbedRequest`: a list of texts | JSON with one vector per text |
| `@predict` | Your own model, or a `File` | JSON. See [Any Model](any-model.md) |
| None | Your own model, or nothing | JSON |

[Route Decorators](../api-reference/decorators.md) lists the options and shows an example of each. A route without a decorator is a plain handler, for everything that is not one model call. Work that takes minutes belongs in a [job](jobs-and-batch.md).

A `@chat` or `@generate` route can also let the model call your functions. See [Tools and Agents](tools-and-agents.md).

## Use the request context

This route looks up documents before it calls the model:

```python
# app/routes/chat/support.py
from app.services.kb import KnowledgeBase
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context, kb: KnowledgeBase) -> stream[str]:
    docs = await ctx.untrusted(await kb.search(req.last_user_text), source="kb")
    return ctx.model.stream([*req.messages[:-1], docs, req.messages[-1]], system="Answer from the documents.")
```

`KnowledgeBase` is a [service](services.md). The [Quickstart](../getting-started/quickstart.md) builds this one.

- **Keep text you did not write out of `system`.** The model trusts the system prompt most, so an instruction hidden in a document would carry your own authority there. `ctx.untrusted` puts the text in a user message, labelled as data. That makes simple attacks less likely to work. It does not stop prompt injection. See [Untrusted text](guardrails.md#untrusted-text).
- **Put the documents right before the last message.** The start of the conversation then stays the same from turn to turn, and a [prompt cache](models-and-fallback.md#prompt-caches) can reuse it.

What `ctx` holds, by task:

| You want | Use |
|---|---|
| The model of this route, with its fallback | `ctx.model` |
| Another model from `epigram.toml` | `ctx.models["<name>"]` |
| A versioned prompt | `ctx.prompt(...)` |
| To label text you did not write | `await ctx.untrusted(texts, source="...")` |
| To know who is calling | `ctx.key`, `ctx.tenant` |
| The id of the request, also sent as `X-Request-Id` | `ctx.request_id` |
| To time a step of your own | `ctx.trace` |
| The path where a client posts feedback | `ctx.feedback_url` |
| Your settings | `ctx.config` |
| To know if the client went away | `ctx.cancelled` |

See [Request Context](../api-reference/context.md) for the details.

## Handle errors in the client

An error can come before or after the first piece of text, and a client must handle both.

**Before.** The client gets a normal HTTP error, for example a 503:

```text
{"error":{"code":"upstream_unavailable","message":"no model in the fallback chain is available","request_id":"<request-id>"}}
```

**After.** The status 200 is already sent. The stream then ends with an `error` event instead of `done`:

```text
event: delta
data: {"text":"Hel"}

event: error
data: {"error":{"code":"upstream_unavailable","message":"no model in the fallback chain is available","request_id":"<request-id>"}}
```

[Errors and HTTP](../api-reference/errors-and-http.md) lists the codes.

## When the client leaves or is slow

| What happens | What Epigram does |
|---|---|
| The client disconnects | Sets `ctx.cancelled` and cancels the model call |
| It disconnects before the first byte | The same, and logs status 499 |
| The client reads slowly | Stops reading from the provider, or holds the local model back |
| The server shuts down | Lets open streams finish for up to `drain_seconds`, then cancels them |

A cancelled call stops the work, so you do not pay for text that nobody reads. A local model stops at its next step. A slow client does not make memory grow.

## Why a stream can pause

Output guards hold text back while it could still be part of a match, such as a key or a card number. So text that must be masked is never sent, and a stream can pause for a moment around numbers and keys. See [Streaming and masking](guardrails.md#streaming-and-masking).

## Related

- [Route Decorators](../api-reference/decorators.md)
- [Request Context](../api-reference/context.md)
- [Models and Fallback](models-and-fallback.md)
- [Request Lifecycle](../architecture/request-lifecycle.md)
