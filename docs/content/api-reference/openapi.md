# OpenAPI and the routes table

epigram describes your app's routes without starting it.

## Overview

| Name | Use it for |
|---|---|
| [`epigram routes`](#epigram-routes) | A table of the routes |
| [`epigram openapi`](#epigram-openapi) | An OpenAPI 3.1 document |
| [`/openapi.json`](#openapijson) | The same document from the running dev server |

The commands import your route files, plan the handlers the way startup does, and describe the result. They do not open storage or load a model, so a local GGUF model that is not downloaded yet does not matter.

## epigram routes

Prints one row per route, sorted by path and then method.

```bash
epigram routes            # table
epigram routes --json     # JSON
```

With `--json` the rows are in `data.routes`:

```json
{"schema": "epigram.cli/1", "command": "routes", "data": {"routes": [...]}, ...}
```

| Field | Type | Description |
|---|---|---|
| `method` | `str` | `GET`, `POST`, `PUT`, `PATCH` or `DELETE`. |
| `path` | `str` | URL path, with `{id}` for a `[id].py` file. |
| `kind` | `str` | `plain`, `chat`, `generate`, `embed` or `predict`. |
| `model` | `str` or `null` | The model name from the decorator. `null` for plain routes. |
| `file` | `str` | Route file, relative to the project root, with `/` between folders. |
| `handler` | `str` | Name of the handler function. |

## epigram openapi

Writes the OpenAPI 3.1 document.

```bash
epigram openapi                  # document on stdout
epigram openapi --out api.json   # write a file
```

| Option | Type | Default | Description |
|---|---|---|---|
| `--out` | path | none | Write to this file instead of stdout. |

The output is deterministic: the same routes give the same bytes, so you can commit it and compare versions.

## What the document contains

| Part | Comes from |
|---|---|
| Paths and methods | Every route, plus `/healthz`, `/readyz` (public), `/metrics` (`admin` scope) and the [`/runs` endpoints](#agent-runs) |
| Path parameters | The handler's signature: `int` becomes `integer`, everything else `string` |
| Request bodies | Your pydantic models, as schemas under `components/schemas` |
| Security | One `bearer` scheme, an API key in `Authorization: Bearer <key>`. Routes with `unsafe_public` and the health endpoints are public |

### AI routes

| Route | Request body | `200` response |
|---|---|---|
| `@chat` | `Chat` | An event stream, or JSON |
| `@generate` | `Generate` | An event stream, or JSON |
| `@embed` | `EmbedRequest` | JSON with `embeddings` and `usage` |
| `@predict` | The route's `input` | JSON with the route's `output` |

`@chat` and `@generate` document two responses. One is `text/event-stream`, with the events `delta`, `done` and `error` under `x-epigram-events`. The other is the JSON completion that a client gets with `"stream": false`.

### Agent runs

Every app serves `GET /runs/{id}`, `POST /runs/{id}/approve` and `POST /runs/{id}/reject`, so they are always in the document, with their request body, response and errors.

| Schema | What it describes |
|---|---|
| `AgentRun` | The answer of the three endpoints |
| `AgentRunCall` | A call that a person has to decide on |
| `AgentRunDecision` | The body of a decision: `call_id` and `status` |
| `AgentRunReport` | The `run` field of a response |
| `SseTool` | The SSE event `tool` |

The `tool` event, the `run` field and the header `X-Epigram-Run-Id` are on the `@chat` and `@generate` routes that can return [`ctx.model.run`](model.md#run). That needs at least one tool in `app/tools/`, and a route that is not public and does not check its whole answer before sending it (an output schema, a custom output guard or blocking moderation).

`run` is optional in the document, because epigram cannot tell from the outside whether a handler returns a run. The fields are explained in [Errors and HTTP](errors-and-http.md#agent-runs).

### Predict routes

**Request body.** The `input` model as `application/json`. With `input=File`, the client can send either form:

- The raw file: `application/octet-stream`, `image/*`, `audio/*` or `video/*`.
- JSON with the `File` schema: `{"data": "<base64>", "media_type", "name"}`.

**Response.** `{"output", "usage", "cost_usd", "request_id"}`. `output` refers to the route's `output` model. `usage` refers to the `PredictUsage` schema, which is `Usage` plus a required `units` number.

**Errors.** Predict operations also list `unsupported_media_type` (415). See [Any Model](../guides/any-model.md).

### Errors

Errors have the shape `{"error": {"code", "message", "request_id"}}`, with one response per status. A response names its codes.

| Route | Codes in the document |
|---|---|
| All route files | `unauthorized`, `forbidden`, `invalid_request`, `rate_limited` (with `Retry-After`), `internal`, `request_timeout` |
| AI routes | Also `provider_key_missing`, `budget_exceeded`, `input_too_large`, `upstream_unavailable`, `timeout` |
| `@chat`, `@generate`, `@predict` | Also `guard_blocked`, `guard_unavailable` |
| `@chat`, `@generate` | Also `schema_failed` |
| `@predict` | Also `unsupported_media_type` |
| `GET /runs/{id}` | `unauthorized`, `not_found`, `invalid_request`, `rate_limited`, `internal`, `upstream_unavailable`, `request_timeout` |
| `POST /runs/{id}/approve` and `/reject` | The same, and `forbidden`, `run_conflict` |

The full list of codes is in [Errors and HTTP](errors-and-http.md#error-codes).

### Extension fields

| Field | On | Description |
|---|---|---|
| `x-epigram-kind` | every route | The route kind. |
| `x-epigram-file` | every route | The source file. |
| `x-epigram-model` | AI routes | The model name. |
| `x-epigram-events` | event streams | The schema of each event. |
| `x-epigram-input` | predict routes | `"json"`, or `"file"` when the whole body is a file. |
| `x-epigram-max-body-bytes` | predict routes with `max_body_bytes` | That limit in bytes. |

## /openapi.json

In the `dev` profile the running app serves the document at `GET /openapi.json`. It is computed once at startup.

- **Who can read it.** Only clients on this machine that come without a reverse-proxy header, the same rule as for Studio.
- **Other profiles** answer `404`.
- **The path is reserved** in every profile, so a route file cannot use it.
