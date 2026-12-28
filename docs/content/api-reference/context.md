# Request Context

`ctx` is the per-request object every handler can receive; declare a `Context` parameter to get it.

```python
# app/routes/chat.py
from epigram import chat, Chat, Context, stream

@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
```

## Members

| Member | Use it for |
|---|---|
| [`ctx.model`](#ctxmodel) | Calling the route's model |
| [`ctx.models[name]`](#ctxmodelsname) | Calling any other configured model |
| [`ctx.untrusted(...)`](#ctxuntrusted) | Giving the model text you did not write |
| [`ctx.prompt(...)`](#ctxprompt) | Reading a prompt version from `prompts/` |
| [`ctx.key`, `ctx.tenant`](#ctxkey-and-ctxtenant) | Finding out who is calling |
| [`ctx.config`](#ctxconfig) | Reading the configuration |
| [`ctx.request_id`](#ctxrequestid) | The id of this request |
| [`ctx.feedback_url`](#ctxfeedbackurl) | The path where a client rates this answer |
| [`ctx.trace`](#ctxtrace) | Adding your own spans to the trace |
| [`ctx.cancelled`](#ctxcancelled) | Stopping long work when the client leaves |

`ctx` is created per request and is not shared between requests. In a job it is `job.ctx`, see [In jobs](#in-jobs).

> **Planned:** `ctx.rag(index)`, a handle for a vector index, arrives in M6b. Its exact form is decided then. See [Roadmap](../contributing/roadmap.md).

## `ctx.model`

The model of this route, with its fallback chain.

```python
return ctx.model.stream(req.messages, max_tokens=512)
```

What it offers depends on the handler:

| Handler | `ctx.model` |
|---|---|
| `@chat`, `@generate` | `complete`, `stream`, `embed` and `run` |
| `@embed` | `complete`, `stream` and `embed` |
| `@predict` | `predict` |
| Plain handlers and jobs | `None`. Use [`ctx.models[name]`](#ctxmodelsname) |

The methods are described in [Model](model.md).

- **Options.** `max_tokens` and `temperature` also come from the request body and the route decorator. Arguments of the call win.
- **More than one call** is fine. Each call is reserved, rate-limited and charged. The response has the sum.
- **Tools.** `ctx.model.run` lets the model call your functions. See [Tools and Agents](../guides/tools-and-agents.md).
- **Prefix cache.** Local models keep the prefix cache of each tenant apart automatically.

## `ctx.models[name]`

Any configured model, by its name in `epigram.toml`. Use it when a handler needs a second model.

```python
vecs = await ctx.models["embedder"].embed(chunk)
```

**Compared with `ctx.model`:**

- The fallback chain applies here too.
- Options of the request body and the decorator do not. Pass `max_tokens` and similar options in the call.
- It has every method of [Model](model.md) except `run`, including `estimate_tokens`.

**Errors.** An unknown name raises `KeyError`.

## `ctx.untrusted`

Wraps text you did not write, such as documents, web pages, emails or tool results, and marks it as data for the model.

```python
await ctx.untrusted(
    texts,
    *,
    source,
    mark="delimit",
) -> Message
```

```python
# app/routes/ask.py
from epigram import Chat, Context, chat, stream
from app.services.kb import KnowledgeBase

@chat(model="fast")
async def post(req: Chat, ctx: Context, kb: KnowledgeBase) -> stream[str]:
    docs = await ctx.untrusted(await kb.search(req.last_user_text), source="kb")
    return ctx.model.stream([*req.messages[:-1], docs, req.messages[-1]], system="Answer from the documents.")
```

| Name | Type | Default | Description |
|---|---|---|---|
| `texts` | `str` or list of `str` | required | The texts. Each one is checked on its own. |
| `source` | `str` | required | Where they come from, for the logs and the label: 1 to 64 letters, digits, `.`, `_` or `-`. |
| `mark` | `"delimit"` or `"words"` | `"delimit"` | `"delimit"` puts a label around each text. `"words"` also puts the character `ˆ` between the words. |

**Returns** a `user` message. Put it right before the last message, so that the start of the conversation stays the same for prompt caches. With no text left, the message says "(nothing found)".

**What it does**, in this order:

1. Removes hidden characters.
2. Looks for injection wording. When `moderation` is on, the safety model checks each text too.
3. Handles a text with a hit as [`[guard] untrusted`](configuration.md#guard) says: `observe` records it, `drop` leaves it out, `block` refuses the request. With `off`, step 2 is skipped.
4. Removes labels that imitate epigram's own, and adds the real ones.

Every later model call of the request also gets a sentence in its system prompt that says the labelled text is data.

**Errors.**

- `guard_blocked` (422) when `untrusted = "block"` and a text has a hit.
- `TypeError` when `texts` is not a string or a list of strings.
- `ValueError` when `source` or `mark` is not valid.

It works in every handler and in jobs. In an [agent run](../guides/tools-and-agents.md) epigram applies it to every tool result, so a tool does not call it for what it returns.

It makes simple attacks less likely to work, and does not stop prompt injection. See [Untrusted text](../guides/guardrails.md#untrusted-text).

## `ctx.prompt`

Returns a prompt version from `prompts/`.

```python
ctx.prompt(
    name=None,
    version=None,
) -> Prompt
```

```python
text = ctx.prompt().render(product="Acme", tone="friendly")
return ctx.model.stream(req.messages, system=text)
```

| Name | Type | Default | Description |
|---|---|---|---|
| `name` | `str` | `None` | Name of the prompt. `None` is the version the route names in `prompt=`. |
| `version` | `str` | `None` | A version such as `"v3"`, together with a name. `None` is the highest version. |

**Returns** a `Prompt`:

| Member | Type | Description |
|---|---|---|
| `name`, `version` | `str` | From the file name, for example `support` and `v3`. |
| `ref` | `str` | Both together: `"support@v3"`. |
| `text` | `str` | The body, without front matter. |
| `variables` | tuple of `str` | The declared variable names. |
| `sha256` | `str` | SHA-256 of the file. |
| `description`, `model` | `str` or `None` | From the front matter. |
| `render(**values)` | `str` | The body with each `{{ name }}` replaced by a `str`, `int` or `float`. |

**Errors.**

- `LookupError` for an unknown name or version, for a version without a name, or when no name is given and the route sets no `prompt=`.
- `ValueError` from `render` for a missing or undeclared variable, and `TypeError` for a value of another type.

The prompt is never sent to the model by itself. See [Prompts, Evals and Feedback](../guides/prompts-evals-feedback.md).

> **Warning:** Send a text that holds input of the user as a user message, never as the system message ([F515](diagnostics.md#f515)).

## `ctx.key` and `ctx.tenant`

The authenticated caller. A tenant is the customer account that owns one or more keys.

```python
return {"tenant": ctx.tenant.name, "profile": ctx.key.limits_profile}
```

| Member | Type | Description |
|---|---|---|
| `ctx.tenant.id` | `str` | Id of the tenant. |
| `ctx.tenant.name` | `str` | Name of the tenant. |
| `ctx.key.id` | `str` | Id of the API key. |
| `ctx.key.prefix` | `str` | The first characters of the key. |
| `ctx.key.tenant_id` | `str` | Id of the tenant that owns the key. |
| `ctx.key.scope` | `"api"`, `"admin"` or `"approve"` | What the key may do. |
| `ctx.key.limits_profile` | `str` | The [`[limits.<profile>]`](configuration.md#limitsprofile) of the key. |
| `ctx.key.revoked_at` | `datetime` or `None` | When the key was revoked. |

**Both are `None`** on a route with `unsafe_public`. Every other route requires a key.

**Kept apart by tenant:** rate limits, budgets, prefix caches, the exact cache and logs.

**The plain API key** is never available after creation, because only its hash is stored. See [Storage and Data](../architecture/storage-and-data.md).

## `ctx.config`

The loaded configuration for the active profile, as a `Config` object. You can also get the same object as a `Config` parameter of a handler or a service.

```python
kb_url = ctx.config.app["kb_url"]
```

See [Configuration and Profiles](../guides/configuration.md).

## `ctx.request_id`

The id of this request, a `str`. The client gets it in the `X-Request-Id` header. In a job it is the id of the job.

## `ctx.feedback_url`

The path where a client posts feedback on this answer, a `str`: `/feedback/<request-id>`. epigram does not add it to the response, so return it when the client should not build it from the `X-Request-Id` header.

```python
from epigram import Context, Message
from pydantic import BaseModel


class Question(BaseModel):
    question: str


class Reply(BaseModel):
    answer: str
    feedback_url: str


async def post(req: Question, ctx: Context) -> Reply:
    completion = await ctx.models["fast"].complete([Message(role="user", content=req.question)])
    return Reply(answer=completion.text, feedback_url=ctx.feedback_url)
```

Clients post a score there with an API key. See [Collect feedback](../guides/prompts-evals-feedback.md#collect-feedback).

## `ctx.trace`

The trace of this request. Add a span around work you want to see in it.

```python
with ctx.trace.span("kb.search", source="kb"):
    docs = await kb.search(req.last_user_text)
```

| Member | Description |
|---|---|
| `span(name, **attrs)` | Opens a span, as a context manager. |
| `trace_id` | The id of the trace. |

See [Traces](../guides/observability.md#traces).

## `ctx.cancelled`

`True` once the client has disconnected. epigram stops the model by itself, so you need this only inside long work of your own.

```python
async for item in source:
    if ctx.cancelled:
        break
```

## In jobs

A job gets its context as `job.ctx`:

- It is metered against the API key and tenant that submitted the job.
- `ctx.model` is `None`. Call models with `ctx.models[name]`.
- `ctx.models[...]` calls are never served from the response cache.

See [`@job`](decorators.md#job).

## In tools

A tool gets the context of the request that started the run. After an approval or a restart the run goes on without that request, and the tool gets a new context:

- `ctx.key` and `ctx.tenant` are the same: those that started the run.
- `ctx.request_id` is the id of the run.
- `ctx.model` is `None`. Call models with `ctx.models[name]`.

## Related

- [Services and Dependency Injection](../guides/services.md)
- [Model](model.md)
