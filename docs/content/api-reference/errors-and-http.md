# Errors and HTTP

Every error of a route uses one JSON shape with a typed code, and streamed responses report late errors as an SSE event.

## Overview

| Section | Use it for |
|---|---|
| [Error body](#error-body) | The JSON shape of every error |
| [Error codes](#error-codes) | What a code means and what to do about it |
| [Streaming](#streaming) | Events, and errors after a stream has started |
| [JSON response](#json-response) | The answer with `"stream": false` |
| [Agent runs](#agent-runs) | Reading a run, and approving what it wants to change |
| [Headers](#headers) | Headers epigram reads and sends |
| [Raise your own error](#raise-your-own-error) | `HTTPError` and the other error classes |

## Error body

The body of every error that has a code:

```json
{"error": {"code": "rate_limited", "message": "Too many requests", "request_id": "<request-id>"}}
```

| Field | Type | Description |
|---|---|---|
| `code` | `str` | A stable machine-readable code, see [Error codes](#error-codes). Test for this one. |
| `message` | `str` | An explanation for people. The wording can change. |
| `request_id` | `str` | Id of the request, the same value as the `X-Request-Id` header. |

A failure at any step returns a typed error and still produces a log record. See [Request Lifecycle](../architecture/request-lifecycle.md).

> **Note:** One response has no such body: a method that the path does not support gets `405` with plain text.

## Error codes

| Group | Codes | Send the same request again? |
|---|---|---|
| [Key and access](#key-and-access) | `unauthorized`, `forbidden`, `provider_key_missing` | No, fix the key first |
| [Limits and budgets](#limits-and-budgets) | `rate_limited`, `budget_exceeded` | Yes, after waiting |
| [The request](#the-request) | `invalid_request`, `input_too_large`, `unsupported_media_type`, `not_found`, `idempotency_conflict`, `run_conflict` | No, change it first |
| [Guards and schema](#guards-and-schema) | `guard_blocked`, `guard_unavailable`, `schema_failed` | Depends on the code |
| [Model and server](#model-and-server) | `upstream_unavailable`, `timeout`, `request_timeout`, `internal` | Yes with backoff, except `internal` |

### Key and access

| Code | HTTP | Description |
|---|---|---|
| `unauthorized` | 401 | The API key is missing, invalid or revoked. Send `Authorization: Bearer <key>` with a valid key. |
| `forbidden` | 403 | The key's scope does not allow this endpoint, or the key started the [run](#agent-runs) it tries to decide on. Use a key with the right scope, or another key. |
| `provider_key_missing` | 403 | The model uses tenant keys and the tenant has no stored provider key. Store one, see [Tenant Keys (BYOK)](../guides/byok.md). |

`provider_key_missing` is sent before any model is called. With `key_source = "tenant"` epigram never falls back to the app key. With `"tenant_or_env"` the code appears only when the app key is not set either.

### Limits and budgets

| Code | HTTP | Description |
|---|---|---|
| `rate_limited` | 429 | The key used up its requests or tokens per minute. Wait for the seconds in `Retry-After`, then retry. |
| `budget_exceeded` | 402 | The worst-case cost of the call would pass the daily or monthly budget. Wait for the budget to reset, raise it in [epigram.toml](configuration.md#limitsprofile), or lower `max_tokens`. |

The message of `budget_exceeded` gives the spend, the amount reserved by calls in progress, and this call's worst case. An early retry helps only when calls in progress finish below their worst case.

Limits and budgets are per process, so several replicas multiply them. A reservation uses an estimate of the input, so the real cost can differ a little from it.

### The request

| Code | HTTP | Description |
|---|---|---|
| `invalid_request` | 422 | The body, a path parameter or another part of the request is not valid. The message says which part. Fix it. |
| `input_too_large` | 413 | More messages than `max_messages`, or more estimated input tokens than `max_input_tokens`. Send fewer or shorter messages. |
| `unsupported_media_type` | 415 | A `@predict` route got a body it cannot read. Send the file as the raw body with its `Content-Type`, or as JSON. |
| `not_found` | 404 | No route matches the path, or the job, the run or its call does not exist. Check the path, the name or the id. |
| `idempotency_conflict` | 409 | The tenant already used this `Idempotency-Key` for the same job with another payload. Use a new key, or send the original payload to get the existing job. |
| `run_conflict` | 409 | The call of an [agent run](#agent-runs) is decided already, its status is not the one you sent, or the 24 hours to decide are over. Read the run to see its state. |

**Common causes of `invalid_request`:**

- A field fails validation.
- The body is larger than `max_body_bytes`.
- The body has a `system` message, and the route does not set [`unsafe_client_system`](decorators.md#policy-opt-outs).
- The `media_type` of a file is not a valid type such as `image/png`.
- `POST /jobs/{name}` names an unknown webhook or has a malformed `Idempotency-Key`.

**Causes of `unsupported_media_type`:**

- A route with `input=File` got no valid `Content-Type`, or a multipart body. Multipart uploads are not supported.
- A JSON route got a non-JSON `Content-Type`.

A file as JSON is `{"data": "<base64>", "media_type": "..."}`. See [Files and media](../guides/any-model.md#files-and-media).

**`not_found` for jobs** means that `POST /jobs/{name}` names no job, or that the caller's tenant has no job with this id (`GET /jobs/{id}`, `POST /jobs/{id}/cancel`).

**`idempotency_conflict`** needs a different payload. The same key with the same payload is not an error: it returns the existing job. See [Idempotency](../guides/jobs-and-batch.md#idempotency).

### Guards and schema

| Code | HTTP | Description |
|---|---|---|
| `guard_blocked` | 422 | A [guard](../guides/guardrails.md) blocked the input or the output. The message never says what matched. Change the input: an input guard blocks the same request again. |
| `guard_unavailable` | 503 | The [safety model](../guides/guardrails.md#safety-model) was busy, too slow or failed, so the text was not let through. Retry with backoff. If it happens often, size the safety model for the load. |
| `schema_failed` | 422 | The output did not match the route's `schema`, also after `on_fail`. A retry may succeed. If it keeps failing, simplify the schema or use [`on_fail`](guard-and-cache.md#guardoutput). |

### Model and server

| Code | HTTP | Description |
|---|---|---|
| `upstream_unavailable` | 503 | All models in the fallback chain failed, or the model is not loaded. The jobs, runs and feedback endpoints also send it while the server shuts down. Retry with backoff. |
| `timeout` | 504 | The upstream model did not answer in time. Retry with backoff. |
| `request_timeout` | 504 | The request ran longer than `request_timeout_s` in [`[policy]`](configuration.md#policy). Ask for less output, or raise the limit. |
| `internal` | 500 | A bug in the app or in epigram. The client gets no details on purpose. |

**Looking up an `internal` error.** Details are in the server log and in the event log record. Use `epigram logs tail` or `epigram traces <request-id>`.

**Status 499** appears only in the log. It means that the client disconnected before the first byte, so nothing was sent.

### Failures the client never sees

epigram handles some failures before it answers:

- With `on_fail="retry:N"` or `"fallback:<model>"`, it asks again when the answer does not match the schema. `schema_failed` appears only after that.
- With a fallback chain, it tries the next model. `upstream_unavailable` appears only when every model has failed. See [Models and Fallback](../guides/models-and-fallback.md).
- A failure in accounting or logging never changes the response.

## Streaming

Chat and generate routes stream over SSE (Server-Sent Events: a long-lived HTTP response of text events).

```text
event: delta
data: {"text": "Hel"}

event: delta
data: {"text": "lo"}

event: done
data: {"finish_reason": "stop", "usage": {...}, "cost_usd": 0.0001, "request_id": "<request-id>"}
```

### Event format

| Event | Data | Description |
|---|---|---|
| `delta` | `{"text": "..."}` | The next piece of text. |
| `tool` | `{"id", "tool", "status"}` | Progress of a tool call in an [agent run](#agent-runs). `status` is `started`, `done`, `failed`, `waiting` (for a person) or `unknown` (a tool that changes data was cut off, so a person must check). Never arguments or results. |
| `done` | `{"finish_reason", "usage", "cost_usd", "request_id"}` | The end of a complete answer. A `schema` route adds `output`, and an agent run adds `run`. |
| `error` | The [error body](#error-body) | The end of a failed answer. No `done` follows. |

### Errors during a stream

- **Before the first byte**, a failure is a normal HTTP error with the JSON body above.
- **After the first byte**, the HTTP status cannot change. epigram sends an `error` event and closes the stream.

```text
event: delta
data: {"text": "Hel"}

event: error
data: {"error": {"code": "timeout", "message": "...", "request_id": "<request-id>"}}
```

A client must treat an `error` event as the end of the stream, and must not wait for `done`.

**Fallback** to another model happens only before the first token is sent.

**Output guards** can end a stream with the code `guard_blocked`. This can be the first event of a 200 response, when the answer starts with something that must be checked across pieces, such as an address. See [Streaming and masking](../guides/guardrails.md#streaming-and-masking).

**Buffered routes** send nothing until the answer is checked, so their failures are plain HTTP errors. These are routes with a `schema`, a custom output guard or output moderation that blocks.

**Disconnects.** When the client disconnects, epigram stops generation upstream.

## JSON response

With `"stream": false` in the request body, a chat or generate route returns one JSON body:

```json
{
  "text": "Hello",
  "finish_reason": "stop",
  "usage": {"tokens_in": 12, "tokens_out": 1, "tokens_cached": 0, "estimated": false},
  "model": "fast",
  "cost_usd": 0.0001,
  "request_id": "<request-id>"
}
```

A `schema` route adds `output`, the validated object. An agent run adds [`run`](#agent-runs). The fields of `usage` are explained in [Usage](model.md#usage).

## Agent runs

A route that returns [`ctx.model.run`](model.md#run) adds `run` to the `done` event and to the JSON response:

```json
"run": {"id": "<run-id>", "state": "waiting_approval", "reason": null,
  "calls": [{"id": "<call-id>", "tool": "refund_order", "arguments": {"order_id": "1042"}, "status": "waiting"}]}
```

`usage` and `cost_usd` of that response cover the request only, not what the run does later.

| Endpoint | Key scope | Description |
|---|---|---|
| `GET /runs/{id}` | any | The run, its answer and the calls that wait |
| `POST /runs/{id}/approve` | `approve` or `admin` | Lets a call run. Body: `{"call_id": "<call-id>", "status": "waiting"}` |
| `POST /runs/{id}/reject` | `approve` or `admin` | Refuses a call. The same body |

The body of a decision:

| Field | Type | Default | Description |
|---|---|---|---|
| `call_id` | `str` | required | The id of the call. |
| `status` | `str` | required | The status of the call that the person saw: `waiting` or `unknown`. If the call has another one now, nothing runs. |

```bash
curl -X POST http://127.0.0.1:3000/runs/<run-id>/approve \
  -H "Authorization: Bearer <approve-key>" \
  -H "Content-Type: application/json" \
  -d '{"call_id": "<call-id>", "status": "waiting"}'
```

All three answer 200 with the run:

| Field | Type | Description |
|---|---|---|
| `run_id` | `str` | The id of the run. |
| `state` | `str` | `running`, `waiting_approval`, `needs_review`, `completed`, `stopped`, `failed` or `expired`. See [States of a run](../guides/tools-and-agents.md#states-of-a-run). |
| `reason` | `str` or `null` | Why the run stopped, failed or expired. |
| `text` | `str` or `null` | The answer of a `completed` run, after the output guards and as [`log_prompts`](../guides/tools-and-agents.md#4-read-the-answer) keeps it. With `"off"` it can be `null`. |
| `calls` | list | The calls a person has to decide on, each with `id`, `tool`, `arguments` and `status`: `waiting`, or `unknown` for a change that was cut off. Empty once the run is over. |
| `steps` | `int` | Model calls so far. |
| `cost_usd` | `float` | Cost of the whole run so far. |
| `created_at`, `updated_at`, `finished_at` | `str` or `null` | Times in UTC. |

**Errors.**

| Case | Answer |
|---|---|
| The key has the `api` scope and sends a decision | `forbidden` (403) |
| The key started this run and sends a decision | `forbidden` (403) |
| No such run or call for the key's tenant | `not_found` (404) |
| The call is decided already, its status is not the one in the body, or the time is over | `run_conflict` (409) |
| No `call_id`, no `status` or another value for it, or another field in the body | `invalid_request` (422) |

The requests count against `requests_per_min`. `/runs` is a reserved path. The steps from start to end are in [Tools and Agents](../guides/tools-and-agents.md#approve-a-change).

## Headers

| Header | Where | Description |
|---|---|---|
| `Authorization` | Request | `Bearer <key>` carries the API key. |
| `X-Request-Id` | Every response | The request id. |
| `X-Epigram-Run-Id` | Responses of a route that returned [`ctx.model.run`](model.md#run) | The id of the [agent run](#agent-runs), sent before the body. The run is saved by then, so `GET /runs/{id}` finds it until the run is deleted. An error has the header too when it came after the run was saved. |
| `Retry-After` | `rate_limited` responses | Whole seconds to wait before the next try, from 1 to 3600. |
| `WWW-Authenticate` | `401` responses | Always `Bearer`. |

## Raise your own error

Raise `HTTPError` in a handler or a service to answer with a status, a code and a message of your own.

```python
HTTPError(
    status,
    code,
    message,
    headers=None,
)
```

```python
from epigram import HTTPError

raise HTTPError(404, "order_not_found", "no order with this number")
```

| Name | Type | Default | Description |
|---|---|---|---|
| `status` | `int` | required | The HTTP status. |
| `code` | `str` | required | A stable code of your own that clients can test for. |
| `message` | `str` | required | Sent to the client as it is, so leave out internal details. |
| `headers` | `dict` of `str` to `str` | `None` | Extra response headers, for example `{"Retry-After": "30"}`. |

The client gets the [error body](#error-body), and the record keeps the status and the code. Once a stream has started, the error arrives as an SSE `error` event instead.

**Exceptions you do not catch:**

| Exception | The client gets |
|---|---|
| A model failure | `upstream_unavailable` (503) or `timeout` (504) |
| Any other exception | `internal` (500), without details |

### Error classes

All can be imported from `epigram`.

| Class | Description |
|---|---|
| `EpigramError` | Base class of all errors that epigram defines. |
| `HTTPError` | An error with an HTTP status, above. |
| `ConfigError` | A problem in `epigram.toml` or in an environment override. The message lists every problem, `diagnostic` holds the first one with a code. The CLI exits with code 2. |
| `StartupError` | A problem in the project's files that stops startup. The message names the file, `diagnostic` holds the coded problem when there is one. |

Error bodies and logs never contain provider keys.
