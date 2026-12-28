# guard and cache

`guard` decorators screen what goes into and out of a model, and `@cache` reuses earlier answers.

## Overview

| Name | Use it for |
|---|---|
| [`@guard.input`](#guardinput) | Checking what the client sends |
| [`@guard.output`](#guardoutput) | Checking the answer before the client gets it |
| [`@guard.custom`](#guardcustom) | A check you write yourself |
| [`GuardResult`](#guardresult) | What your own check returns |
| [`@cache`](#cache) | Answering repeated requests from a store |

```python
from epigram import GuardResult, cache, guard
```

Put them under the route decorator, on the `post` function of a `@chat`, `@generate` or `@predict` [route](decorators.md). The [`[guard]`](configuration.md#guard) defaults run on these routes even without a guard decorator.

> **Warning:** Guards detect known patterns. They reduce risk but cannot guarantee that a model never produces harmful or leaked content, and they do not stop prompt injection or jailbreaks. See [Security](../guides/security.md).

## guard.input

Checks the request before the model sees it.

```python
guard.input(
    *,
    pii=None,
    blocklist=None,
    max_chars=None,
    detectors=None,
    injection=None,
    moderation=None,
    mode=None,
)
```

```python
# app/routes/chat.py
from epigram import Chat, Context, chat, guard, stream

@chat(model="fast")
@guard.input(pii="mask", max_chars=8000, injection="block")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
```

Every option starts at `None`, which means "use the project setting". The Default column names that `[guard]` key, with its own default in brackets.

| Name | Type | Default | Description |
|---|---|---|---|
| `pii` | `"mask"`, `"block"` or `"allow"` | `input_pii` (`"allow"`) | Personal data in the input. `mask` replaces it with a typed placeholder, `block` rejects the request. |
| `detectors` | list of detector names | `input_detectors`, then `[pii] detectors` | Which [PII detectors](#pii-detectors) run. |
| `blocklist` | path or list of `str` | none | Phrases to reject. File format and matching: [Blocklists](../guides/guardrails.md#blocklists). |
| `max_chars` | positive `int` | no limit of its own | Most characters of the checked texts together. |
| `injection` | `"off"`, `"observe"` or `"block"` | `injection` (`"observe"`) | Known injection wording. |
| `moderation` | `"off"`, `"observe"`, `"block"`, or a `dict` of category to one of them | `moderation` (`"off"`) | The [safety model](../guides/guardrails.md#safety-model). In a `dict`, a category that is not listed is off. |
| `mode` | `"enforce"` or `"observe"` | `mode` (`"enforce"`) | `"observe"` records and blocks nothing. Masking still happens. |

**When it runs.** After the body is parsed, the input caps and the request rate limit, and before the cache lookup, the budget check and the model call. Moderation runs after the cache lookup.

**Errors.** A blocked request counts against the request rate limit.

| Code | HTTP | Description |
|---|---|---|
| `guard_blocked` | 422 | A check refused the request. |
| `guard_unavailable` | 503 | The safety model could not check the request. |

## guard.output

Checks the answer before it reaches the client and the cache.

```python
guard.output(
    *,
    schema=None,
    blocklist=None,
    pii=None,
    detectors=None,
    on_fail="block",
    images=None,
    links=None,
    link_hosts=None,
    leak=None,
    moderation=None,
    mode=None,
)
```

```python
# app/routes/answer.py
from pydantic import BaseModel

from epigram import Context, Generate, Message, generate, guard, stream

class Answer(BaseModel):
    answer: str
    sources: list[str]

@generate(model="fast")
@guard.output(schema=Answer, on_fail="retry:1", pii="mask")
async def post(req: Generate, ctx: Context) -> stream[str]:
    return ctx.model.stream([Message(role="user", content=req.prompt)])
```

As for `guard.input`, the Default column names the `[guard]` key that applies when an option is not set.

| Name | Type | Default | Description |
|---|---|---|---|
| `schema` | pydantic model class | none | Required shape of a `@chat` or `@generate` answer. On `@predict` it is [F406](diagnostics.md#f406), because `output=` is checked already. |
| `on_fail` | `str` | `"block"` | What happens after a schema mismatch: `"block"`, `"retry:N"` (N from 1 to 3) or `"fallback:<model>"`. |
| `pii` | `"mask"`, `"block"` or `"allow"` | `output_pii` (`"mask"`) | Personal data in the answer. |
| `detectors` | list of detector names | `output_detectors` (`["secret"]`) | Which [PII detectors](#pii-detectors) run. `pii="mask"` without `detectors` masks secrets only. |
| `blocklist` | path or list of `str` | none | Phrases to reject, as for `guard.input`. |
| `images` | `"allow"`, `"observe"`, `"strip"` or `"block"` | `images` (`"strip"`) | Images from hosts that are not listed, and [style sheets](../guides/guardrails.md#style-sheets-in-an-answer). |
| `links` | `"allow"`, `"observe"`, `"strip"` or `"block"` | `links` (`"observe"`) | Links to hosts that are not listed. |
| `link_hosts` | list of `str` | `link_hosts` (`[]`) | Allowed hosts. A list here replaces the project list. |
| `leak` | `"off"`, `"observe"` or `"block"` | `"off"`, no `[guard]` key | A leak is 12 or more consecutive words of the system prompt in the answer. |
| `moderation` | as for `guard.input` | `moderation` (`"off"`) | The safety model. `"block"` buffers the whole answer ([F409](diagnostics.md#f409)). |
| `mode` | `"enforce"` or `"observe"` | `mode` (`"enforce"`) | `"observe"` records and blocks nothing. Masking and stripping still happen. |

**Schema: how the model is asked.** See [Schema output](../guides/guardrails.md#schema-output).

- A hosted model uses the provider's structured-output mode when `[providers.<name>] structured_output = true`. Otherwise the schema goes in the system message.
- A local model uses constrained decoding, plus a short description of the schema.

**Schema: what the client gets.** epigram validates every answer with pydantic before it is sent. It adds `output`, the validated object, to the JSON response and to the SSE `done` event.

**Schema: what `on_fail` does.** It repeats the handler's last model call, with the same messages and options. A handler that made no model call fails at once.

**Streaming.** The scanner keeps state across chunks, so a phone number split over two tokens is still caught. Text is held back only while it could still be part of a match, so masked text is never sent. With the defaults, plain prose is sent at once. See [Streaming and masking](../guides/guardrails.md#streaming-and-masking).

**Errors.** Once a stream has started, the code arrives in an SSE `error` event.

| Code | HTTP | Description |
|---|---|---|
| `guard_blocked` | 422 | A check refused the answer. |
| `guard_unavailable` | 503 | The safety model could not check the answer. |
| `schema_failed` | 422 | The answer does not match `schema` after `on_fail`. |

## guard.custom

Runs a check you write.

```python
guard.custom(
    fn,             # async fn(text, ctx) -> GuardResult
    *,
    on="input",
)
```

```python
# app/guards/competitors.py
from epigram import Context, GuardResult

async def no_competitors(text: str, ctx: Context) -> GuardResult:
    if "acmecorp" in text.lower():
        return GuardResult.block("competitor name")
    return GuardResult.ok()
```

Use it on a route with `@guard.custom(no_competitors)`. See [Custom guards](../guides/guardrails.md#custom-guards).

| Name | Type | Default | Description |
|---|---|---|---|
| `fn` | async function | required | Takes `(text, ctx)` and returns a [`GuardResult`](#guardresult). `ctx` is the [request context](context.md). |
| `on` | `"input"` or `"output"` | `"input"` | Which side it checks. `"output"` needs the complete answer, so a streaming route is buffered ([F409](diagnostics.md#f409)). |

**Errors.** `GuardResult.block` gives `guard_blocked` (422). A guard that raises, or returns something else, gives `internal` (500).

## GuardResult

The return value of a custom guard. Make one with a constructor:

| Constructor | Description |
|---|---|
| `GuardResult.ok()` | The text passes unchanged. |
| `GuardResult.block(reason)` | The request fails with `guard_blocked`. `reason` is logged with PII redacted and never sent to the client. |
| `GuardResult.replace(text)` | The text passes, replaced by `text`. |

Fields:

| Field | Type | Default | Description |
|---|---|---|---|
| `allowed` | `bool` | required | Whether the text passes. |
| `reason` | `str` or `None` | `None` | Why it was blocked, for the log. |
| `replacement` | `str` or `None` | `None` | The text to use instead. |

## Order

**Input:**

1. Hidden characters
2. `max_chars`
3. Blocklist
4. PII
5. Injection wording
6. Custom guards, in decorator order (top first)
7. Cache lookup
8. Moderation

**Output:**

1. Links, images and control characters
2. Leak
3. Blocklist
4. PII
5. Schema
6. Custom guards
7. Moderation

**Turning the defaults off.** `unsafe_no_guard=True` on the route decorator turns the `[guard]` defaults off for that route. Options set on a guard decorator still apply, and `ctx.untrusted` keeps its checks. See [Policy opt-outs](decorators.md#policy-opt-outs).

## Errors at startup

A guard that is used wrongly stops the app when it loads:

| Code | Description |
|---|---|
| [F406](diagnostics.md#f406) | Wrong route kind, repeated decorator, bad value, unreadable blocklist or unknown fallback model. |
| [F407](diagnostics.md#f407) | A schema the local engine cannot enforce. |
| [F410](diagnostics.md#f410) | Moderation without a classifier that can do it. |
| [F212](diagnostics.md#f212) | A bad custom guard. |

## PII detectors

The names to use in `detectors`, `[pii]` and `[guard]`.

| Detector | Finds | How a match is checked |
|---|---|---|
| `email` | Email addresses | Pattern match |
| `phone` | Phone numbers | Indonesian mobile forms, or `+` with 8 to 15 digits |
| `card` | Payment card numbers | Known card network prefix plus Luhn checksum |
| `nik` | Indonesian national ID number | 16 digits with a region code and birth date shape |
| `npwp` | Indonesian tax ID number | Dotted form, or 15 digits after the word `NPWP` |
| `iban` | International bank account numbers | Mod-97 checksum |
| `secret` | Provider keys and tokens | Known key prefix, 16 characters or more |

A checksum is a formula over the digits of a number. It cuts false positives, because random digits rarely pass it. The exact rules and their limits are in [epigram-core](../architecture/epigram-core.md#pii).

## @cache

Answers a repeated request from a store, without calling the handler or the model.

```python
@cache(
    *,
    exact=True,
    ttl=None,
    per_tenant=True,
)
```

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
| `exact` | `bool` | `True` | Match on a hash of the request. `False` is [F405](diagnostics.md#f405): there is no semantic cache yet. |
| `ttl` | `str` or `None` | `None` | How long an entry lives: a number and `s`, `m`, `h` or `d`. `None` uses `[cache] default_ttl` (`"1h"`). |
| `per_tenant` | `bool` | `True` | Keep each tenant's entries separate. `False` shares them across tenants ([F804](diagnostics.md#f804)). |

It stacks with `@chat`, `@generate` and `@predict`, in either order. Any other route kind is F405.

> **Note:** Keep `per_tenant=True` unless the answers are safe to share. With it on, one customer never receives another customer's answer.

**A hit** replays the stored answer: one SSE `delta` plus `done`, or the JSON body. It costs nothing and records the original cost as `saved_usd`. The event log field `cache` is `miss` or `exact`.

**The key** is a SHA-256 hash. Any change to one of these parts is a miss:

- the route, its kind and its decorator options
- the model chain, with the settings that change output
- the route's prompt version
- the route's guard settings, after the `[guard]` defaults are applied
- the request: messages or prompt, `max_tokens` and `temperature`, or the `@predict` input as the handler gets it, with secrets and excluded fields
- the path parameters

The `stream` flag is not part of the key. What counts as a change to a custom guard is in [The key](../guides/caching.md#the-key).

**The lookup** comes after auth, body parsing, the input caps, the request rate limit and the input guards. It comes before the token bucket, the budget check and the handler.

**The store** happens after the response has been sent, and only for a successful, complete response. A request that a guard flagged in observe mode, or that a check could not read, is not stored.

**What is stored.** The answer as the client received it, after the output guards, whatever `log_prompts` says. The prompt text is never stored. A replay does not run the output guards again, but an answer stored under old guard settings is never served under new ones.

**Where and how long.** Entries live in `metadata.db` and expire at their TTL. Above `[cache] max_bytes`, the least recently used go first. `epigram purge --tenant` deletes a tenant's entries.

> **Planned:** The `semantic` option (a similarity threshold) and a custom `key` function ship with the semantic cache (M6b).

## Related

- [Guardrails](../guides/guardrails.md)
- [Caching](../guides/caching.md)
- [Request Lifecycle](../architecture/request-lifecycle.md)
- [Errors and HTTP](errors-and-http.md)
