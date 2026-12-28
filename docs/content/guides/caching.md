# Caching

How to cache model responses so repeated requests cost nothing.

`@cache` stores a finished response and returns it for the same request, so epigram skips the handler and the model call. It works on `@chat`, `@generate` and `@predict` routes. The steps below add it to a route and show a hit. They need a project from the `chat` template and an API key, see [Quickstart](../getting-started/quickstart.md).

## 1. Add a cache to a route

```python
# app/routes/faq.py
from epigram import Chat, Context, cache, chat, stream


@chat(model="fast")
@cache(ttl="1h")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
```

## 2. Send the same request twice

Start the app with `epigram dev`. Then run this command two times in another terminal:

```bash
export APP_KEY="<your-key>"
curl http://127.0.0.1:3000/faq \
  -H "Authorization: Bearer $APP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "What are your hours?"}], "stream": false}'
```

```text
{"text":"Hello from mock","finish_reason":"stop","usage":{"tokens_in":0,"tokens_out":0,"tokens_cached":0,"estimated":false},"model":"fast","cost_usd":0.0,"request_id":"<request-id>"}
```

This is the second answer. It has the same text as the first one, and zero usage.

## 3. Check the hit rate

```bash
epigram costs --by route
```

```text
Usage since <date> by route
ROUTE  CALLS  TOKENS IN  TOKENS OUT  UNITS  COST USD  CACHE HITS  HIT RATE  SAVED USD
-----  -----  ---------  ----------  -----  --------  ----------  --------  ---------
/faq   2      5          3           0      0.000000  1           50.0%     0.000000
TOTAL  2      5          3           0      0.000000  1           50.0%     0.000000
```

`SAVED USD` is zero here because the mock model is free.

## Options

```python
@cache(exact=True, ttl="1h", per_tenant=True)
```

| Option | Type | Default | Description |
|---|---|---|---|
| `exact` | `bool` | `True` | Match on a hash of the request. The only mode today. |
| `ttl` | `str` | `[cache] default_ttl` (`"1h"`) | How long an entry lives: a number and `s`, `m`, `h` or `d`, such as `"30m"`. |
| `per_tenant` | `bool` | `True` | Keep each tenant's entries separate. `False` shares them across tenants ([F804](../api-reference/diagnostics.md#f804)). |

The store has one size limit, `[cache] max_bytes` (default 268435456). Above it, the least recently used entries are evicted. See [epigram.toml](../api-reference/configuration.md#cache).

On a plain or `@embed` route `@cache` is [F405](../api-reference/diagnostics.md#f405). It is not the local engine's prefix cache, which reuses computed prompt state rather than whole answers. See [Inference Engine](../architecture/inference-engine.md#prefix-cache).

The answer of an [agent run](tools-and-agents.md) is never stored, because its tools did something for that one request.

> **Planned:** A semantic cache, which matches similar questions, comes in M6b. `@cache(semantic=...)` is rejected until then.

## What a hit does

The lookup comes after auth, body parsing, the input caps, the request rate limit and the input guards. It comes before the token bucket, the budget check and your handler.

| | Hit | Miss |
|---|---|---|
| Answer | The stored one: one SSE `delta` plus `done`, or the JSON body for `"stream": false` | The route runs as usual |
| Request rate limit | Charged | Charged |
| Token limit and budget | Not charged | Charged |
| Recorded usage and cost | Zero. The cost of the original answer is recorded as `saved_usd` | As usual |

### What gets stored after a miss

Only a successful, complete response is stored: status 200, finish reason `stop` or `length`, not cancelled, and only after its last check passed. These are never stored:

- errors and blocked responses,
- a request that is cut off, for example by a server shutdown while a guard still runs,
- an answer when a guard flagged the request or the answer in observe mode,
- an answer when a check of the safety model failed.

## The key

The key is a SHA-256 hash. A change to anything in this list is a miss:

- **Route.** Method, path, route kind, decorator options and the values of the path parameters.
- **Models.** The fallback chain with the settings that change output: provider, model id, path, entry, endpoint, request form and default `max_tokens`.
- **Prompt.** The version from `prompt=`, with the SHA-256 of its file.
- **Guards.** See [Guards and the key](#guards-and-the-key).
- **epigram.** The version.
- **Request.** Normalized messages (role and content) or the prompt, `max_tokens` and `temperature`. For `@predict`, the input as your handler gets it; a `File` counts by media type, name and SHA-256.

Not in the key:

- The `stream` flag, so an answer stored from a streaming request replays as JSON too.
- Prices and key source.

### Secrets and unreadable values in a predict input

For `@predict` the key reads the parsed input, not its JSON. So it also covers what the JSON hides: a `SecretStr`, `SecretBytes` or `Secret`, a field with `exclude=True`, private attributes, and a field whose serializer drops something. Two rules follow:

- **An input that holds such a secret or excluded field gets a key made with a random value of this process.** A plain hash of a short secret, such as a PIN, could be found by trying them all. The random value is never stored, so these entries are not found again after a restart, or by another process.
- **An input that holds a value epigram cannot read in full is not cached.** An example is an object of a class of your own that is not a pydantic model or a dataclass. The server logs one warning per route with the name of the type, and the event record has no `cache` field.

### Guards and the key

The key is built from the request after the input [guards](guardrails.md). The stored answer is the one the client received, after the output guards. A replay does not run the output guards again.

The route's guard settings are part of the key, after the `[guard]` defaults are applied:

- every option of both sides, and `unsafe_no_guard`,
- a hash of each blocklist's content,
- the schema and `on_fail`,
- custom guards by name, file and values,
- the version of the injection rules,
- the classifier and its model.

So an answer stored before a change is never served after it, also across restarts.

### Custom guards and the key

A custom guard is in the key with the content of the whole file it is written in, its default values and the values it closes over. `guard.custom(at_most(100))` changed to `at_most(5)` is a miss, and so is any edit of that file. A guard written in the route file makes every edit of the route a miss. The same holds for the file of a `schema` class, as its validators are code.

Three things are not seen:

- **Code in other modules.** A helper that the guard imports can change without a miss.
- **Data the guard reads while it runs**, from a file, the environment or a service.
- **Objects without a stable form.** Numbers, text, containers, enums, patterns, dataclasses, pydantic models, functions and classes count with their values. Of any other object, such as a client or a lock, only the type counts, so that the cache survives a restart. A guard that is a method counts the attributes of its object by the same rules.

After such a change, stop the server and delete the rows of `cache_entries`, or wait for the TTL.

A value that differs on every start, such as a start time in a closure, makes every start begin with an empty cache.

## Tenant isolation

| Setting | Who shares entries |
|---|---|
| `per_tenant=True` (default) | Callers of one tenant. A lookup never sees another tenant's entries |
| `per_tenant=False` | All tenants. One tenant's answer can reach another |
| A route with `unsafe_public=True` | Every anonymous caller of that route, because there is no tenant |

Use `per_tenant=False` only when answers hold no tenant data. `epigram check` warns ([F804](../api-reference/diagnostics.md#f804)), and the [owned-code ledger](owned-code.md) records a `shared_cache` entry.

## What is stored

Entries live in the `cache_entries` table of `metadata.db` (see [Storage and Data](../architecture/storage-and-data.md)), survive restarts, and expire at their TTL.

- **Not stored in the cache:** the prompt text and the input. The key is only a hash of them.
- **Stored:** what a replay needs. That is the response text (or the `@predict` output JSON), the finish reason, the model that served it, and the original usage and cost.

The response text is stored as the client got it, after the output guards, whatever `[storage] log_prompts` says. A redacted answer could not be replayed. `log_prompts` governs the event log, which records a hit like any request (redacted by default).

> **Warning:** Do not cache a route whose answers contain personal data unless that is acceptable until the TTL ends. `epigram purge --tenant <id>` deletes a tenant's entries. `shared` and `public` entries carry no tenant id and are not removed by it.

## Measure the effect

| Where | What |
|---|---|
| Event log record of a `@cache` route | `cache`: `miss` or `exact`, and on a hit `saved_usd`. See [Observability](observability.md#request-log) |
| `epigram costs` | The columns `CACHE HITS`, `HIT RATE` and `SAVED USD`. See [CLI](../api-reference/cli.md#epigram-costs) |
| `/metrics` | `epigram_cache_requests_total{route,result}` and `epigram_cache_saved_usd_total{route}` |

## Limits and gotchas

- A request with a different `temperature` or `max_tokens` is a different entry.
- The cache lives on one node. Replicas do not share entries.
- `@cache` applies to routes only. A job's `ctx.models[...]` calls are never cached.

## Related

- [guard and cache](../api-reference/guard-and-cache.md)
- [Route Decorators](../api-reference/decorators.md)
- [Jobs and Batch](jobs-and-batch.md)
- [Request Lifecycle](../architecture/request-lifecycle.md)
- [Storage and Data](../architecture/storage-and-data.md)
