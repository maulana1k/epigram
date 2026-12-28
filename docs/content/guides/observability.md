# Observability

How to see what epigram is doing: traces, logs, metrics, health checks and cost reports.

Every request writes one record with its trace, its cost and, by default, its text with personal data redacted. The steps below read that record for one request. They need a project from the `chat` template and an API key, see [Quickstart](../getting-started/quickstart.md). [epigram Studio](../studio/introduction.md) shows the same data in the browser.

## 1. Send a request

Start the app with `epigram dev`. In another terminal:

```bash
export APP_KEY="<your-key>"
curl http://127.0.0.1:3000/chat \
  -H "Authorization: Bearer $APP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "mail someone@example.com please"}], "stream": false}'
```

The answer has a `request_id`. It is also in the `X-Request-Id` header.

## 2. Find it in the log

```bash
epigram logs tail
```

```text
<time>  200  POST   /chat  0ms  fast in=8 out=3 $0.000000  key=<key-id>  req=<request-id>
    [untrusted] in: user: mail <EMAIL> please
    [untrusted] out: Hello from mock
    pii: email=1
```

The line shows the status, the route, the latency, the model, the tokens, the cost and the key. The email address is redacted. `[untrusted]` marks text that came from a request or a model.

The command prints the last 50 records. `--follow` keeps watching, and `--route`, `--status` and `--key` filter. A new record can take a second to appear.

## 3. Open its trace

```bash
epigram traces <request-id>
```

```text
request <request-id>  trace <trace-id>  POST /chat  status 200  0.3ms
span                                   start    duration  status
epigram.request                      0.013ms     0.296ms  ok      | ###############################|
  epigram.auth                       0.038ms     0.011ms  ok      |   ##                           |
  epigram.body                       0.050ms     0.026ms  ok      |     ###                        |
  epigram.policy                     0.093ms     0.004ms  ok      |         #                      |
  epigram.limits                     0.098ms     0.005ms  ok      |          #                     |
  epigram.budget                     0.169ms     0.009ms  ok      |                 #              |
  epigram.handler                    0.179ms     0.010ms  ok      |                  ##            |
  epigram.stream                     0.197ms     0.080ms  ok      |                    #########   |
    epigram.model                    0.210ms     0.019ms  ok      |                     ###        | model=fast attempt=1 outcome=ok key_source=env ttft_ms=0.009
  epigram.account                    0.277ms     0.012ms  ok      |                            ##  |
```

Each line is one step of the request, with its start, duration and status. Without an id, the command shows the most recent request.

## 4. See what it cost

```bash
epigram costs --by key --since 7d
```

`--by` groups by `key`, `tenant`, `model`, `route` or `key_source`. The columns are explained in [CLI](../api-reference/cli.md#epigram-costs).

## Traces

A trace is the record of one request, split into spans (timed steps). Every pipeline step emits a span under the root span `epigram.request`:

| Span | Step |
|---|---|
| `epigram.auth` | API key check |
| `epigram.body` | Body read and validation |
| `epigram.policy` | Input caps (`max_messages`, `max_input_tokens`) |
| `epigram.limits` | Request and token buckets |
| `epigram.budget` | Budget reservation of the worst-case cost |
| `epigram.guard.input` | Input guards. With the defaults only, it appears when a check found something |
| `epigram.guard.output` | Output guards. Appears under the same condition |
| `epigram.guard.moderation` | The safety model's check of the input, when it can block |
| `epigram.cache` | The cache lookup of a `@cache` route |
| `epigram.handler` | Your handler |
| `epigram.stream` | Reading the model's output and sending it (SSE or JSON) |
| `epigram.model` | One model attempt. A fallback chain shows one span per attempt. See [Model spans](#model-spans) |
| `epigram.tool` | One tool call of an [agent run](tools-and-agents.md), with the attributes `tool` and `outcome` (`done`, `failed` or `unknown`). Never arguments or results |
| `epigram.account` | Usage, cost, rate-limit correction, and the budget reservation settled to the real cost |

Plain routes have `epigram.auth`, `epigram.body` (when they take a body), `epigram.limits` and `epigram.handler`. A step turned off by an `unsafe_*` option is a span with status `skipped` and the attribute `reason` (for example `unsafe_no_limits`). Span status is `ok`, `error` or `skipped`.

### Model spans

An `epigram.model` span has these attributes:

| Attribute | Value |
|---|---|
| `model` | The model that was called |
| `attempt` | The number of the attempt, from 1 |
| `outcome` | `ok`, `error` or `cancelled` |
| `ttft_ms` | Time to first token |
| `key_source` | `env` or `tenant` |
| `canary` | `true` when the request was routed to a model's canary; absent otherwise |
| `reason` | Why an extra call happened; absent on a normal first call |

| `reason` | Meaning |
|---|---|
| `upstream_error` | The previous model of the chain failed |
| `schema_retry`, `schema_fallback` | A schema route's `on_fail`. See [Worst-case number of model calls](models-and-fallback.md#worst-case-number-of-model-calls) |
| `guard` | A call of the safety model |

### Your own spans

Add your own spans with `ctx.trace.span(name, **attrs)`:

```python
from epigram import Context

async def get(ctx: Context):
    with ctx.trace.span("kb.lookup", source="faq") as span:
        hits = await search("refund policy")
        span.set(hits=len(hits))
        if not hits:
            span.error("no match")
    return hits
```

Rules for names and values:

- Names match `[a-z0-9_.-]{1,64}` and may not start with `epigram.` (`ValueError`).
- Attribute values are `str`, `int`, `float` or `bool` (`TypeError` otherwise). `span.error(message)` sets status `error` and stores the message as the attribute `error`.
- A custom span nests under the custom span it is opened in, else under `epigram.handler`. Model calls made inside a custom span nest under it.
- At most `[observe] max_spans` spans (default 256) are stored per request. Extra spans are counted in the trace's `dropped` field and in `epigram_trace_spans_dropped_total`.
- `ctx.trace.trace_id` is the trace id: 32 lowercase hex characters. When the request carries a valid W3C `traceparent` header, its trace id is used, so the trace joins the caller's trace. epigram never sends `traceparent` to model providers.

### How traces are stored

Traces are always stored locally, inline in each request's log record (field `trace`). So every logged request has its trace, and retention and purge cover traces too. Sending traces to another tool is opt-in and off by default.

Text in your span attributes and error messages follows `log_prompts` (see [Log privacy](#log-privacy)); numbers and booleans are always stored.

```json
"trace": {"trace_id": "<32 hex>", "dropped": 0, "spans": [
  {"i": 0, "parent": null, "name": "epigram.request", "start_ms": 0.0, "dur_ms": 12.3, "status": "ok", "attrs": {}}]}
```

`start_ms` is measured from the start of the request, `parent` is the index `i` of the parent span.

You can also read a trace on the Studio [Logs](../studio/monitor.md#logs) page or with the MCP tool `epigram_traces`. See [CLI](../api-reference/cli.md#epigram-traces).

### OTLP export

OpenTelemetry (OTLP) is a common standard for sending traces to tools such as Grafana or Jaeger. Set an endpoint in `epigram.toml` to turn export on:

```toml
[observe.otlp]
endpoint = "https://<collector-host>:4318"
headers_env = "OTLP_HEADERS"   # env var holding "k=v,k2=v2", for example an auth header
sample_ratio = 1.0
```

epigram sends each finished request's trace to `<endpoint>/v1/traces` as OTLP/HTTP with JSON encoding, using `httpx`. It adds no dependency. With an empty `endpoint` epigram creates no exporter, no background task and no connection.

- **Never blocks a request.** Traces go into a queue of 2,048. A background task sends them in batches of up to 64, about once a second.
- **Failures are dropped and counted.** epigram retries a batch up to 3 times for network errors and HTTP 408, 429, 502, 503 and 504 (it honours `Retry-After`), then drops it. A full queue drops the new trace. Failed batches show in `epigram_otlp_export_failures_total`.
- **Shutdown flushes** what is queued within `[server] drain_seconds`; the rest is dropped.
- **No text by default.** Only span names, timings, numbers (token counts and cost included) and the non-text pipeline attributes (`model`, `outcome`, `key_source`, `reason`) leave the process. String attributes on your own spans, error messages and prompt or output text are sent only with `include_text = true`, which logs a startup warning ([F805](../api-reference/diagnostics.md#f805)).
- **Sampling.** `sample_ratio` keeps a fixed share of traces, chosen by trace id.

> **Planned:** Collector response bodies are not read, so a collector's partial-success warnings are not surfaced.

### Tokens and cost in exported traces

Exported traces carry token counts and cost, so the tool that receives them can show token use. These are numbers, never text, and need no setting. They are added to the export only: `epigram traces` and Studio do not show them on spans.

| Attribute | Span | Type | Description |
|---|---|---|---|
| `gen_ai.usage.input_tokens` | `epigram.model` | integer | Input tokens of the call, cached input tokens included |
| `gen_ai.usage.output_tokens` | `epigram.model` | integer | Output tokens of the call |
| `epigram.cost_usd` | `epigram.model` | double | Cost of the call, from your configured prices |
| `epigram.usage_estimated` | `epigram.model` | boolean | `true` when the usage is an estimate, because the model reported none or the call was cut off; absent otherwise |
| `epigram.request.tokens_in` | `epigram.request` | integer | `tokens_in` of the [request record](#request-log) (AI routes and `epigram eval`) |
| `epigram.request.tokens_out` | `epigram.request` | integer | `tokens_out` of the same record |
| `epigram.request.cost_usd` | `epigram.request` | double | `cost_usd` of the request record |

> **Note:** The `gen_ai.` names come from the [OpenTelemetry GenAI conventions](https://github.com/open-telemetry/semantic-conventions-genai), where they are still marked as in development. They may change in a later epigram release, and dashboards that use them must then change too.

**Sum one kind of span.** Add up `gen_ai.usage.*` and `epigram.cost_usd` over `epigram.model` spans, or the `epigram.request.*` values over `epigram.request` spans, not both.

The two sums can differ, because the request record is the sum of the handler's `ctx.model` and `ctx.models[name]` calls and the calls that a schema's `on_fail` repeats:

| Case | Model span | Request record |
|---|---|---|
| A call of the safety model | Has its usage. Counts in `epigram costs` | Not included |
| A call that a background task ends after the response | Has its usage. Counts in `epigram costs` | Not included |
| A handler that returns text without calling a model | None | Estimated usage |
| Model spans over `max_spans` | Not exported | Included |
| A cache hit of a `@cache` route | None | 0 |

Which spans have usage:

- **Failed attempts** before the first token have none. The model of the chain that answered has it. An attempt that failed after it produced text has an estimate, also when a fallback then answered.
- **Cut-off calls** (the client left, a timeout, an error after the first token) have the estimate that epigram charges for them, with `epigram.usage_estimated`, unless the model had already reported its usage.
- **Models without tokens**, such as most `@predict` models, have `epigram.cost_usd` and no token counts.
- **Jobs** write no trace, so their model calls are not exported.

## Request log

Each request writes one record to the event log, a set of append-only files under `[storage].path`. A logging failure never changes the response.

Failed requests are logged too, with the typed error code.

### Fields of every record

| Field | Meaning |
|---|---|
| `request_id`, `ts` | Identity and time (`ts` in milliseconds since the epoch) |
| `tenant_id`, `key_id` | Who called |
| `route`, `method` | What was called |
| `status`, `error_code` | Result. 499 when the client left, or the server stopped the request, before the first byte |
| `latency_ms` | Total time |
| `trace` | The request's trace (see [Traces](#traces)) |

### Fields of AI routes

| Field | Meaning |
|---|---|
| `model` | The model that served the request, after fallback. With several calls, the one of the last `ctx.model` call |
| `ttft_ms` | Time to first token |
| `tokens_in`, `tokens_out` | The sum of the handler's model calls and of schema retries, without the safety model. `tokens_in` includes cached input tokens for every provider |
| `tokens_cached` | Input tokens read from the local prefix cache or the provider's prompt cache |
| `cost_usd` | Cost of the same calls |
| `finish_reason`, `cancelled` | Why generation ended, and whether the request was cut off (the client disconnected or the server shut down) |
| `key_source` | Where the model's provider key came from: `env` or `tenant` |
| `input`, `output` | Prompt and output text, as [`log_prompts`](#log-privacy) says |
| `pii` | With `log_prompts = "redacted"`: how many matches of each kind were redacted, for example `{"email": 1}`. Never the values |
| `guard` | What the guards did, on `@chat`, `@generate` and `@predict` routes and any request that used `ctx.untrusted`. See [Guard records](#guard-records) |
| `cache`, `saved_usd` | `@cache` routes: `miss` or `exact`, and on a hit the cost saved |
| `prompt` | Routes with `prompt=`: the [prompt version](prompts-evals-feedback.md), for example `"support@v3"` |
| `canary` | `true` when the route's model sent this request to its [canary](models-and-fallback.md#canary); absent otherwise. `model` is then the canary or one of its fallbacks |

### Records of agent runs

An [agent run](tools-and-agents.md) that waits for a person ends its request. What happens after the decision, or after a restart, is a record of its own:

| Field | Value |
|---|---|
| `method` | `RUN` |
| `request_id` | The id of the run |
| `route` | The route that started the run |
| `tokens_in`, `tokens_out`, `cost_usd` | This part only, not the whole run |
| `trace` | The model calls and tools of this part |
| `input`, `output` | No text. The conversation is saved with the run, see [What is recorded](tools-and-agents.md#what-is-recorded) |

A run that waits several times writes one such record for each part.

### Guard records

```json
"guard": {
  "input": {"action": "would_block", "pii": {}, "blocklist": 0, "custom": [], "checks": [
    {"check": "hidden_text", "mode": "enforce", "action": "pass", "ms": 0.012},
    {"check": "injection", "mode": "observe", "action": "would_block", "rules": ["override.en.1"], "score": 5, "version": "2026.12", "ms": 0.133}]},
  "output": {"action": "strip", "pii": {}, "blocklist": 0, "custom": [], "checks": [
    {"check": "images", "mode": "enforce", "action": "strip", "counts": {"image": 1, "image_stripped": 1}}]},
  "policy": "7fedba16609e", "flagged": true}
```

| Field | Meaning |
|---|---|
| `action` | The strongest action of the side: `pass`, `replace`, `mask`, `strip`, `error` (a check could not run), `would_block` (observe mode) or `block` |
| `pii`, `blocklist`, `custom` | Matches by kind, number of hits, results of custom guards |
| `checks` | One entry per check that ran, see below |
| `schema`, `retries` | Output side: the schema result, and extra model calls |
| `held_max_bytes` | Output side: most bytes held back in a stream |
| `policy` | A short hash of the route's guard settings. It changes when they change |
| `flagged` | `true` when a guard blocked, would have blocked, or could not run a check that can block |
| `unsafe_no_guard` | `true` on a route with that opt-out |

An entry of `checks` has `check`, `mode`, `action`, and where they apply `source` (of `ctx.untrusted`), `rules`, `score`, `version`, `counts` and `ms`. `check` is one of `hidden_text`, `max_chars`, `blocklist`, `pii`, `injection`, `custom`, `moderation`, `untrusted`, `images`, `links`, `control`, `leak`. The record never holds the text that matched, a phrase of a blocklist, or an address.

## The dev recorder

In the `dev` profile, epigram records more than the event log holds, so that Studio can show everything one request caused. It needs no setting. No other profile records any of this.

| Recorded | What it holds |
|---|---|
| Model calls | The final messages as they were sent, options such as `temperature`, the names of the tools offered, the answer, finish reason, tokens, cost, times and the provider's error |
| Errors | Type, message, the stack with a few lines of your own code around the failing one, and which frame is yours. Repeats of the same error are counted together |
| Log lines | What your code writes with Python `logging`: level, logger, message and time |
| Cache misses | Why a `@cache` route found no answer, and why it did not store the new one |
| Links | Which agent run or job a request started |

Every attempt of a model is a call of its own, with the reason it was made:

| `reason` | Description |
|---|---|
| `first` | The normal call. |
| `upstream_error` | A fallback, because the model before it failed. |
| `schema_retry` | The answer did not match the output schema, so the same model was asked again. |
| `schema_fallback` | The answer did not match the output schema, so another model was asked. |
| `guard` | A guard asked a model. |

Good to know:

- **Text follows `log_prompts`** as in [Log privacy](#log-privacy). With `off`, no prompt, answer, error message or log message is stored. Text of a request that a guard flagged is not kept.
- **Secrets are hidden in every mode**, also in `full`: provider keys, epigram keys, tenant keys, authorization headers and secrets from your configuration. Values that look like none of these cannot be recognised.
- **Answers are recorded as the model gave them**, before output guards change them. `log_prompts` still applies.
- **No variables are stored.** An error shows your code, never the values in it.
- **Entries appear when the request, run or job attempt ends.** A process that crashes loses the entries of what was still running.
- **`print` is not recorded.** Use `logging`. Lines below your logging level are not recorded either; Python's default level is `WARNING`.
- **A log line outside of any request has no request to belong to**, so a guard that flags a request does not remove it. The same goes for a thread you start yourself with `threading.Thread`; `asyncio.to_thread` keeps the link.

The data is in `epigram-data/dev-recorder.db`. It is kept for at most 7 days and up to 64 MiB, and survives the restarts of `epigram dev`. You can delete the file at any time. See [Storage and Data](../architecture/storage-and-data.md#dev-recorder-file).

## Log privacy

```toml
[storage]
log_prompts = "redacted"     # "off" | "redacted" | "full"
log_retention_days = 30
```

| `log_prompts` | Stored |
|---|---|
| `off` | No prompt or output text |
| `redacted` (default) | Text with personal data replaced by typed placeholders such as `<EMAIL>` and `<PHONE>`, using the detectors in `[pii] detectors`. On `@predict` routes long whole numbers are replaced too |
| `full` | Raw text |

The setting covers prompt and output text, string attributes of your own spans and span error messages. With `off` those strings are not stored.

It also covers the text of an [agent run](tools-and-agents.md#what-is-recorded), from the moment the run ends. An open run keeps its text, because it needs it to go on.

Two cases store less than the setting says, also with `full`:

- **A request that a guard flagged** keeps no text at all: not in the record, the trace or the server log. `[guard] log_flagged_text = true` turns that off.
- **An answer that is checked as a whole** is stored only after its checks passed. That is an answer with a `schema`, a custom output guard or moderation that blocks, and the output of `@predict`. When a check fails, times out or is cut off, the record has no output text.

Redaction runs once per request, when the record is written after the response has been sent, so it adds no latency to streaming.

> **Note:** Redaction is not a guarantee of anonymisation. The scanner finds only the supported formats. See [What redaction misses](#what-redaction-misses).

> **Warning:** `full` stores personal data in plain form. Use it only where you have a legal basis and a retention plan. `epigram check` warns about `full` outside the dev profile ([F803](../api-reference/diagnostics.md#f803)).

### What redaction misses

Found: email, phone (Indonesian `08`, `62` and `+62` forms and E.164), card numbers with a known network prefix that pass Luhn, NIK, NPWP (the dotted form, or 15 digits after the word `NPWP`), IBAN and provider key prefixes.

Not found:

- names, addresses and free-text birth dates,
- bank account numbers without a checksum,
- identifiers split by unusual separators,
- text in images or audio,
- encoded data (base64, URL-encoded).

Other 16-digit numbers with a valid-looking region code and date can be flagged as a NIK. The NIK and NPWP rules and the card network prefixes are unverified against an official source. See [epigram-core](../architecture/epigram-core.md#pii) for the exact rules.

`epigram pii scan <file>` shows what the scanner finds, as kinds and offsets only.

### Delete records

- **By age.** Retention deletes whole log segments older than `log_retention_days`, at startup and every 24 hours. [Agent runs](tools-and-agents.md#what-is-recorded) are deleted as long after they finished.
- **One customer.** Stop the server and run `epigram purge --tenant <id>`. It rewrites the event log without the tenant's records and deletes its stored keys. It also deletes the whole file of the [dev recorder](#the-dev-recorder). See [CLI](../api-reference/cli.md#epigram-purge).

epigram sends no telemetry anywhere by itself.

## Metrics

The `/metrics` endpoint returns Prometheus text format. It needs a key with the `admin` scope; point Prometheus or any compatible scraper at it with that key.

**Requests**

| Series | Type | Labels |
|---|---|---|
| `epigram_requests_total` | counter | `route`, `status` |
| `epigram_errors_total` | counter | `route`, `code` |
| `epigram_policy_rejections_total` | counter | `route`, `reason` |
| `epigram_request_latency_seconds` | histogram | `route` |
| `epigram_active_streams` | gauge | none |

**Models and cost**

| Series | Type | Labels |
|---|---|---|
| `epigram_tokens_total` | counter | `model`, `direction` (`in` or `out`) |
| `epigram_cost_usd_total` | counter | `model` |
| `epigram_model_requests_total` | counter | `model`, `outcome`, `canary` (`true` or `false`) |
| `epigram_model_latency_seconds` | histogram | `model` |
| `epigram_ttft_seconds` | histogram | `model` |
| `epigram_fallbacks_total` | counter | `route`, `from_model`, `to_model` |
| `epigram_model_key_source_total` | counter | `model`, `key_source` |
| `epigram_engine_*` (local models only) | gauge or counter | `model`. See [Local Models](local-models.md#metrics) |

**Guards and cache**

| Series | Type | Labels |
|---|---|---|
| `epigram_guard_actions_total` | counter | `route`, `side` (`input` or `output`), `action` |
| `epigram_guard_checks_total` | counter | `route`, `side`, `check`, `action` |
| `epigram_guard_errors_total` | counter | `check` |
| `epigram_guard_check_seconds` | histogram | `check` (input checks and the safety model) |
| `epigram_guard_holdback_bytes` | histogram | `route` |
| `epigram_pii_redactions_total` | counter | `kind` |
| `epigram_schema_failures_total` | counter | `route`, `model` |
| `epigram_cache_requests_total` | counter | `route`, `result` |
| `epigram_cache_saved_usd_total` | counter | `route` |

**Logs and traces**

| Series | Type | Labels |
|---|---|---|
| `epigram_event_write_failures_total` | counter | none |
| `epigram_trace_spans_dropped_total` | counter | none |
| `epigram_otlp_export_failures_total` | counter | none |

How labels work:

- `route` is the route template (`/orders/{id}`), never the raw path. No series is labelled by tenant or key.
- Each series family holds at most 1000 label sets. Further ones are counted under the label value `other`.
- Series without labels read 0 from the first scrape, so alerts can use them.

> **Planned:** The series for batching and the engine queue (`epigram_batch_size`, `epigram_queue_seconds`), and for jobs and webhooks (`epigram_job_runs_total`, `epigram_webhook_deliveries_total`) are exposed, but nothing records them yet.

Worth an alert: `epigram_guard_errors_total` rising means that a guard cannot check texts, for example because the safety model is overloaded.

Compute percentiles in your metrics system from the latency histogram.

## Health checks

| Endpoint | Meaning |
|---|---|
| `/healthz` | The process is up |
| `/readyz` | Storage is writable and the primary model of every AI route is loaded. Returns 503 with the reasons otherwise |

A local model must have finished loading before `/readyz` is ready. Use `/healthz` for liveness and `/readyz` for load balancer readiness. `epigram doctor` runs similar checks from the command line.

## Drift

> **Planned:** Not built yet. The [Roadmap](../contributing/roadmap.md#what-is-planned) has the distribution of model outputs in v0.2: how classes, scores, answer lengths and stop reasons are spread, and how that changes over time.

Until then, compare tokens, latency and errors per route in the [metrics](#metrics), and run your [evals](prompts-evals-feedback.md) after a provider changes a model.

## Limits and gotchas

- Stats are per process. With several replicas you must aggregate in your metrics system.
- Costs rest on your configured prices. See [Models and Fallback](models-and-fallback.md).

## Related

- [CLI](../api-reference/cli.md)
- [Request Context](../api-reference/context.md)
- [epigram.toml](../api-reference/configuration.md)
- [Errors and HTTP](../api-reference/errors-and-http.md)
- [Storage and Data](../architecture/storage-and-data.md)
- [Request Lifecycle](../architecture/request-lifecycle.md)
