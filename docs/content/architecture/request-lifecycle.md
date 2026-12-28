# Request Lifecycle

Every AI route (`@chat`, `@generate`, `@embed`, `@predict`) runs the same request pipeline: eight steps, with guards and the exact cache slotted between them.

## The steps at a glance

| Step | What it does | Errors |
|---|---|---|
| 1. Auth | Finds the key, its tenant and scope | `unauthorized` (401), `forbidden` (403) |
| 2. Parse, input caps, rate limit | Checks the size and form of the body, then the limits | `invalid_request` (422), `input_too_large` (413), `rate_limited` (429) |
| 3. Budget | Reserves the worst-case cost | `budget_exceeded` (402) |
| 4. Route model | Picks the primary model, then the fallbacks | |
| 5. Call model | Streams deltas from the model | `provider_key_missing` (403), `upstream_unavailable` (503), `timeout` (504), `request_timeout` (504) |
| 6. Stream to client | Sends events or one JSON body | An SSE `error` event after the first byte |
| 7. Account | Records usage and cost | Logged, never returned |
| 8. Log | Writes the event record and metrics | Logged, never returned |

```text
Client       Starlette + runtime        epigram-core (C++)       Model              Storage
  | request      |                          |                    |                   |
  |------------->| 1 auth (key hash)        |                    |                   |
  |              |------------------------->| 2 ratelimit        |                   |
  |              | 3 budget                 |                    |                   |
  |              | 4 route (primary/fallback)                    |                   |
  |              |----------------------------------------------->| 5 call model     |
  |<---- SSE ----| 6 stream  <---- deltas (rings or HTTP) -------|                   |
  |              | 7 account (usage, cost)  |----------------------------------------->|
  |              | 8 log (evlog, metrics)   |----------------------------------------->|
```

- Steps 5 and 6 overlap: text is sent while the model is still producing it.
- Steps 1 to 5 together are the secure-by-default policy pack. A route opts out of a part only with an `unsafe_*` option (see [Policy opt-outs](../api-reference/decorators.md#policy-opt-outs)).
- A failure at any step returns a typed error (see [Errors and HTTP](../api-reference/errors-and-http.md)) and still produces a log record.
- Each step also emits a trace span (a timed record of one step), stored in the request's log record. See [Traces](../guides/observability.md#traces).

## Pipeline steps

### Step 1: Auth

`Authorization: Bearer <key>` maps to a tenant, key and scope, using a hashed lookup and a constant-time compare. Auth is skipped only on a route with `unsafe_public`.

The request timeout already runs here: auth and the body read in step 2 count against `request_timeout_s`.

### Step 2: Parse, input caps and rate limit

In this order:

1. The body is size-checked and validated.
2. The input caps from `[policy]` apply: `max_messages` and `max_input_tokens`. `max_output_tokens` lowers the output cap.
3. The request and token buckets of the key are charged, in C++ `ratelimit`. The token bucket is charged the estimated input plus the output cap.

A `rate_limited` answer carries `Retry-After` in whole seconds.

### Step 3: Budget

The call's worst-case cost is reserved against the daily and monthly budget: the input estimate plus the output cap, at the priciest model of the fallback chain. The request is refused when spend, plus the reservations of calls in progress, plus this one would pass the limit.

The handler's first `ctx.model` call uses this reservation. It adds to it when it sends more than the client's messages (a `system` text, `ctx.untrusted` blocks, schema instructions) or asks for more output. Each further call reserves for itself.

### Step 4: Route model

The primary model, then the fallback chain. Fallback happens only before the first token is sent.

### Step 5: Call model

A hosted adapter, the mock or the local engine streams deltas. Each attempt of the fallback chain is its own `epigram.model` span. If every model fails, the error is `upstream_unavailable`, or `timeout` for a timeout.

**Tenant keys.** A hosted model with `key_source = "tenant"` or `"tenant_or_env"` first resolves the provider key. It uses the requesting tenant's stored key. When the tenant has none, `"tenant_or_env"` uses the app key, and `"tenant"` fails with `provider_key_missing` before any model is called. See [Tenant Keys (BYOK)](../guides/byok.md).

**Request timeout.** Steps 1 to 6 run under `request_timeout_s`, counted from the request start. Over it, the model call is cancelled and the client gets `request_timeout`, or an SSE `error` event once streaming has started.

### Step 6: Stream to client

The client gets SSE, or one JSON body with `"stream": false`.

- The pipeline reads the first delta before it commits to a 200, so a failure before the first token is a plain JSON error.
- An error after the first byte becomes an SSE `error` event.
- Generation stops upstream when the client disconnects.

### Step 7: Account

Real usage (provider-reported or engine-counted) and cost are recorded, the rate limit is corrected, and the budget reservation is released and replaced by the real cost. The request's usage and cost are the sum of its calls.

Every call of the handler is charged:

| Call | Charge |
|---|---|
| Finished, also when its answer was not used | The real cost |
| Cancelled, or failed, after its first token | The estimated input and the text it had produced |
| Cancelled before its first token | Its input estimate, or the price of one call |
| Failed before its first token | Free in epigram. After the provider's own timeout the provider may still bill it |

### Step 8: Log

The event log record holds the request's trace and, depending on `log_prompts`, PII-redacted (default), raw or no prompt and output text. Metrics are updated too. Redaction runs here, once, after the response has been sent.

### After the response

Steps 7 and 8 never change the response (decision D10). They run after the last byte of a streamed response has been sent, in the same request task, so the client is not kept waiting for bookkeeping. The request is still recorded before its task ends, and a graceful drain waits for it.

When the task itself is cancelled, as a server does when the time for a graceful shutdown is over, the request is recorded as cancelled and nothing is cached.

## Guards and cache

Guards apply to `@chat`, `@generate` and `@predict` routes. The exact cache applies only to routes with `@cache`. Within the steps above the order is:

1. **Auth and body.** Auth runs, then the body is size-checked and validated. A `system` message anywhere in the body, on any route, is refused with `invalid_request` (422), unless the route sets `unsafe_client_system`.
2. **Input caps** from `[policy]`. A request they reject uses no rate limit.
3. **Rate limit.** The request bucket. On a route without `@cache` also the token bucket.
4. **Input guards**: hidden characters, `max_chars`, blocklist, PII, injection wording, custom.
5. **Cache lookup**, keyed on the masked request. A hit replays the stored answer here. On a miss, a `@cache` route takes the token bucket.
6. **Input moderation**, when it can block: the safety model checks the text. Moderation that only observes runs next to the model call instead.
7. **Budget and model.** The budget is reserved, then the model is routed and called (steps 3 to 5). `ctx.untrusted` checks its texts when the handler calls it.
8. **Output guards** on each delta: links, images and control characters, the leak check, the blocklist, then PII masking. Only released text is sent.
9. **Account and log.** The cache store happens after the response was sent, and only for an answer marked complete, which is the last step after all checks.

### When a guard blocks

- **Input guards.** The answer is `guard_blocked` (422) and nothing below runs. The request counts against the request bucket, and its token estimate is returned.
- **Input moderation.** A hit is `guard_blocked` (422). When the safety model fails or is too slow, the request ends with `guard_unavailable` (503) unless `on_error = "allow"`.
- **A scanner error** fails closed with `internal` (500).

When an input guard changed the text, the input caps apply again to the changed text.

The record carries `guard` with counts and actions, never values.

### Agent runs

A route that returns `ctx.model.run` goes through the same steps. Step 5 repeats: the model answers or asks for tools, epigram runs the tools, and the model gets the results.

- Every model call of the run is reserved, rate-limited and charged like any other call of the handler.
- When a call waits for a person, the request ends. After the decision the run goes on in the server, outside any request. That part has the budget and the output guards, but not the request timeout or the token bucket.
- That part writes a log record of its own, with the method `RUN`.
- The run is saved before its first model call, and the response starts at the first event of the run. So the header `X-Epigram-Run-Id` always names a saved run.
- When the run ends, `log_prompts` is applied to its stored text in the same transaction.

See [Tools and Agents](../guides/tools-and-agents.md).

### Buffered answers

A route with a `schema`, a custom output guard or output moderation that blocks is buffered. The complete answer is checked first: the output guards of point 8, then the schema with `on_fail`, custom guards and moderation. Then it is sent at once.

- Until then its text is kept apart and used only to count tokens, so an answer that fails its checks is in no record.
- `on_fail` repeats the messages and options of the handler's last model call.
- Output moderation that only observes runs after the answer was sent.

See [Guardrails](../guides/guardrails.md) and [Caching](../guides/caching.md).

## Why this order

- **Cheap checks first.** Auth, guards, rate limit and budget run before any model call, so a rejected request costs almost nothing.
- **Rate limits before guards.** A request blocked by a guard still counts against the request rate limit, and a rate-limited request never reaches the guards, so custom guards cannot be run unthrottled.
- **Guards before the cache.** A blocked request never reaches the cache, and the cache holds only output that passed.
- **Budget before the call.** Money is reserved before it is spent, at the worst case, so concurrent requests cannot all pass a budget that fits fewer of them. The input is an estimate, so billed usage can still differ from it, and spend can pass a budget by that error.
- **Accounting never changes the answer.** A bug in logging cannot break a response the user already received.

## Streaming and backpressure

**Slow client.** For the local engine, text goes through a lock-free ring per stream and a self-pipe wakes the event loop. When the ring is full, that stream's text waits in an overflow buffer, and other streams are not affected. For a hosted provider, the adapter stops reading from the socket.

**Client gone.** The cancel flag is set and the upstream read is cancelled.

**Batched writes.** Writes to the client are batched without adding delay:

1. The first delta is sent on its own as soon as it exists.
2. After that, deltas that are already waiting when the pipeline asks for the next one go out in one write, as separate `delta` events. An example is several tokens the engine produced while the event loop was busy.
3. As soon as the model has nothing ready, whatever is buffered is sent.

The events on the wire are the same as without batching. See [Inference Engine](inference-engine.md) and [epigram-core (C++)](epigram-core.md).

## Plain handlers

Plain `get`, `post` and similar handlers in route files get an epigram context and return JSON. They run a shorter pipeline, all under `request_timeout_s`:

1. Auth.
2. The body size check and parse, when the handler takes a body.
3. The request rate limit (`requests_per_min`).
4. The handler.

Each opt-out works as on AI routes.

### Model calls through `ctx.models`

A call through `ctx.models[name]`, from a plain or an AI handler, gets the per-call part of the policy pack:

- **Before the call:** input caps, output cap, token rate limit and budget reservation.
- **After the call:** cost, token correction and usage are recorded against the caller's key, or the shared `public:<METHOD> <path>` identity with `unsafe_public`.

A `ctx.models` stream that an AI handler returns as its response uses the request's own reservation, topped up when its model costs more. It is accounted once, by step 7.

Built-in endpoints (`/healthz`, `/readyz`, `/metrics`, `/_epigram`) are listed in [Epigram](../api-reference/epigram-app.md).

## Related

- [Overview](overview.md)
- [Observability](../guides/observability.md)
- [Guardrails](../guides/guardrails.md)
