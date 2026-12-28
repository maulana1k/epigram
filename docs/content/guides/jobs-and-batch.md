# Jobs and Batch

How to run long or bulk work in the background with progress, retries, resume after a crash and webhooks.

A job is background work that outlives a single HTTP request, such as embedding thousands of documents. A client submits it with `POST /jobs/<name>`, gets a job id at once, and asks for the state later. An in-process runner does the work.

The steps below build one with a mock model. They need a project from the `chat` template and an API key, see [Quickstart](../getting-started/quickstart.md).

## 1. Add an embedding model

Add a mock model to `epigram.toml`. Replace it with a real one later:

```toml
[models.embedder]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
```

## 2. Write the job

`epigram generate job embed-docs` writes a starting file. Change it to this:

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

Job files live in `app/jobs/`. The decorator registers the job. The second parameter is the payload type: epigram validates the request body against it.

## 3. Submit the job

Start the app with `epigram dev`. In another terminal:

```bash
export APP_KEY="<your-key>"
curl -X POST http://127.0.0.1:3000/jobs/embed-docs \
  -H "Authorization: Bearer $APP_KEY" \
  -H "Idempotency-Key: import-2026-12-21" \
  -H "Content-Type: application/json" \
  -d '{"rows": ["first document", "second document"]}'
```

```text
{"job_id":"<job-id>","state":"queued"}
```

The answer is `202` and comes right away. With the `Idempotency-Key`, sending the same command again returns the same job instead of a second one.

## 4. Follow the job

```bash
curl http://127.0.0.1:3000/jobs/<job-id> -H "Authorization: Bearer $APP_KEY"
```

```text
{"job_id":"<job-id>","name":"embed-docs","state":"succeeded","attempt":1,"progress":{"done":2,"total":2},"error":null,"webhook":null,"created_at":"<ISO 8601>","updated_at":"<ISO 8601>","finished_at":"<ISO 8601>"}
```

`state` is `queued`, `running`, `succeeded`, `failed` or `cancelled`. On the server you can also use `epigram jobs show <job-id>`, which needs no key. To be told instead of asking, add a [webhook](#webhooks).

## Job options

| Option | Type | Default | Description |
|---|---|---|---|
| `name` | `str` | required | Job name, used in the URL. |
| `concurrency` | `int` | `1` | Most runs of this job at the same time. `[jobs] workers` (default 2) caps all jobs together. |
| `retries` | `int` | `0` | How often a failed run is retried before the job is `failed`. |

`job.ctx` is a `Context` metered against the API key that submitted the job. Every `ctx.models[name]` call gets the same input caps, output cap, rate limit and budget check as a route, and its cost lands on that key. Jobs count against [budgets](security.md#rate-limits-and-budgets) like any call. They are never served from the [response cache](caching.md).

> **Note:** `/jobs` is a reserved path. A route file under `app/routes/jobs/` is refused.

## Use a service in a job

A job handler has exactly two parameters, the `Job` and the payload. Unlike a route or a tool, it cannot receive a [service](services.md), a port or `Config`: a third parameter stops startup with [F206](../api-reference/diagnostics.md#f206). `epigram check` does not report this yet, but a test that uses the `client` fixture does.

Create what the job needs inside the handler, from `job.ctx.config`, and close it at the end:

```python
# app/jobs/daily_digest.py
from pydantic import BaseModel

from app.services.desk import Desk
from epigram import Job, job


class DailyDigest(BaseModel):
    pass


@job("daily-digest")
async def daily_digest(job: Job, req: DailyDigest) -> None:
    desk = Desk(job.ctx.config)
    await desk.startup()
    try:
        async for chunk in job.chunks(await desk.open_reports(job.ctx.tenant.name), size=5):
            ...
    finally:
        await desk.shutdown()
```

This `Desk` is a second instance with its own connection. What the routes' `Desk` holds in memory is not in it, so share data through the database or file behind the service.

> **Planned:** Services as parameters of a job handler, in v0.2. See [Roadmap](../contributing/roadmap.md).

## Endpoints

| Endpoint | Answer |
|---|---|
| `POST /jobs/{name}` | `202` with `job_id` and `state` |
| `GET /jobs/{id}` | `200` with the job status |
| `POST /jobs/{id}/cancel` | `200` with the job status. A finished job is returned unchanged |

A submit takes an optional `Idempotency-Key` header and an optional `?webhook=<name>` query. The key needs the `api` scope, and the usual request rate limit and body size limit apply.

| Error | When |
|---|---|
| `404 not_found` | The job id belongs to another tenant. Jobs belong to the tenant of the key |
| `409 idempotency_conflict` | The same `Idempotency-Key` with a different payload |
| `422` | The body does not match the payload type. The error never repeats the input back |
| `422` | The payload has a `system` message (`Message`). A client must not write the system prompt |

### What epigram keeps of a payload

The payload is stored as JSON until the job is pruned. It may hold personal data, so epigram never logs or returns it: the status contains neither the payload nor a checkpoint. A failed attempt's stored `error` is `<ExceptionType>: <message>` and follows `[storage] log_prompts` (redacted by default).

The payload type cannot hold a `SecretStr`, `SecretBytes` or `Secret`, or a field with `exclude=True`, because their JSON has lost the value. Such a job stops startup with [F206](../api-reference/diagnostics.md#f206). Store the secret elsewhere and send a reference to it.

A custom serializer that drops part of a value is not detected: the job gets, and the `Idempotency-Key` compares, what the serializer wrote.

## Idempotency

An `Idempotency-Key` makes a repeated submit safe. It is unique per tenant and job name:

- The same key with the same payload returns the existing job (still `202`), so a client can retry after a timeout without starting a second job.
- The same key with a different payload is `409 idempotency_conflict`.

This is enforced by a unique database constraint, not by checking first, so two simultaneous submits cannot both win. The key is 1 to 255 printable characters. It is stored as sent, so do not put personal data in it.

## Progress and resume

| In the handler | What it does |
|---|---|
| `job.chunks(items, size)` | Yields slices of `items`. Saves a checkpoint and the progress after each finished chunk |
| `job.progress(done, total)` | Reports progress yourself |
| `await job.save({...})` | Saves a checkpoint of your own |
| `job.checkpoint` | Reads that checkpoint back |

Job state lives in SQLite and survives restarts. After a crash or a kill the job resumes at the first chunk that did not finish, not from the start.

> **Note:** Because resume restarts at the last checkpoint, a chunk may run twice. Make the work inside a chunk safe to repeat. Pass the same items in the same order on every attempt.

Before each chunk the job stops if:

- it was cancelled,
- the key that submitted it was revoked (the job ends `cancelled`), or
- the server is shutting down.

On a graceful shutdown the runner stops taking jobs, lets each run finish its current chunk, and hands the job back to the queue. The attempt does not count. Runs still going at the shutdown deadline are cancelled and handed back with their last checkpoint.

## Retries and crashes

| What happens | What epigram does |
|---|---|
| The handler raises | Retries with a growing delay while `attempt <= retries`, then marks the job `failed` |
| The server process dies mid-job | Hands the job back to the queue at the next start. It resumes from its checkpoint |
| The process died more than `retries + 1` times with this job running | Marks the job `failed`, so a job that crashes the process cannot loop forever |

## Webhooks

A webhook tells your system that a job finished. To set one up:

### 1. Declare the endpoint

```toml
[webhooks.ops]
url = "https://ops.example.com/epigram-jobs"
secret_env = "OPS_WEBHOOK_SECRET"
```

If `epigram dev` is running, do step 2 first. It restarts when you save this file, and an app with a job does not start while the variable is missing.

### 2. Set the signing secret

Put the value in the server's environment, then restart the app:

```bash
export OPS_WEBHOOK_SECRET="<a-long-random-value>"
```

`epigram test` and `epigram eval` load the same configuration, so they need the variable too.

### 3. Name the webhook when you submit

```bash
curl -X POST "http://127.0.0.1:3000/jobs/embed-docs?webhook=ops" \
  -H "Authorization: Bearer $APP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"rows": ["first document"]}'
```

An unknown name is `422 invalid_request`.

### 4. Check the delivery

```bash
epigram jobs show <job-id>
```

```text
webhook:    ops
delivery:   delivered after 1 attempt(s)
```

These are the last two lines, once your endpoint has answered.

### Where a webhook may go

URLs come only from `epigram.toml`, never from a request: a client cannot make epigram call an address of its choice (SSRF). At startup epigram checks that:

- `secret_env` is set and non-empty ([F114](../api-reference/diagnostics.md#f114)),
- the URL is `https://` (`http://` only in the `dev` profile), and
- the URL has no `user:password@` part.

### What is sent

When the job reaches `succeeded`, `failed` or `cancelled`, epigram writes a delivery to SQLite and sends it:

```json
{"type": "job.finished", "delivery_id": "<32 hex>",
 "job": {"id": "<job-id>", "name": "embed-docs", "state": "succeeded", "attempt": 1,
         "created_at": "<ISO 8601>", "finished_at": "<ISO 8601>"}}
```

The body never contains the payload, the checkpoint, the output or the error text. Fetch details with `GET /jobs/{id}`.

### Delivery and retries

- A `2xx` answer within 10 seconds is a delivery. Anything else (another status, a timeout, a connection error) is retried.
- There is 1 attempt plus 5 retries, with waits of 10, 20, 40, 80 and 160 seconds. Then the delivery is `failed`.
- Redirects are never followed: a `3xx` counts as a failed attempt.
- Deliveries are stored, so pending ones survive a restart. Delivery is at least once: after a crash an in-flight delivery is sent again, so deduplicate on `delivery_id`.
- Outcomes are in `epigram jobs show` and in the server log: webhook name, job id, attempt and HTTP status or exception type, never the secret, URL or body.

### Verify the signature

Each delivery has a header `Epigram-Signature: t=<unix seconds>,v1=<hex>`:

- `t` is the send time of that attempt.
- `v1` is HMAC-SHA256 (a keyed hash that proves the message came from epigram) of the string `t + "." + body`, keyed with the secret, over the exact bytes of the body.

Check both the signature and the timestamp, and reject old timestamps, to prevent replay of captured requests:

```python
import hashlib
import hmac
import time


def valid(secret: bytes, header: str, body: bytes, tolerance_s: int = 300) -> bool:
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    try:
        t = int(parts.get("t", ""))
        given = parts.get("v1", "").encode("ascii")
        if abs(time.time() - t) > tolerance_s:
            return False
    except (ValueError, UnicodeEncodeError, OverflowError):
        return False  # a malformed header is a failed check, not an error
    expected = hmac.new(secret, f"{t}.".encode() + body, hashlib.sha256).hexdigest().encode()
    return hmac.compare_digest(expected, given)  # bytes: a str with non-ASCII text would raise TypeError
```

Parse the JSON only after the signature matches. epigram ships the same check as `epigram.jobs.webhooks.verify(secret, header, body)`, which also returns `False` (never raises) on a malformed header.

## Inspect jobs

```bash
epigram jobs list --state running
epigram jobs show <job-id>
epigram jobs cancel <job-id>
```

`epigram jobs` reads and writes the project's database directly, so it works while a server runs and needs no API key.

`epigram jobs cancel` stops a running job at its next chunk. Unlike `POST /jobs/{id}/cancel`, it does not send the job's webhook.

Coding agents use the read-only `epigram_jobs` MCP tool. See [CLI](../api-reference/cli.md#epigram-jobs) and [MCP](../api-reference/mcp.md).

## Limits and gotchas

- Jobs run in the same process as your API. Heavy jobs compete with live traffic for CPU. Lower `concurrency` and `[jobs] workers` on small machines.
- Single node only. Do not run one job store from several replicas.
- Finished jobs are kept `[jobs] keep_finished_days` days (default 7), then pruned. `epigram purge --tenant <id>` deletes a tenant's jobs and webhook deliveries.
- A failure in a job file (import error, duplicate job name, a handler that is not `async def (job, payload)`) stops startup with [F206](../api-reference/diagnostics.md#f206).
- Large embedding batches release the GIL in `epigram-core` so the event loop stays free.
- The metric series `epigram_job_runs_total` and `epigram_webhook_deliveries_total` are exposed but not recorded yet.

## Related

- [Caching](caching.md)
- [Route Decorators](../api-reference/decorators.md)
- [Request Context](../api-reference/context.md)
- [Errors and HTTP](../api-reference/errors-and-http.md)
- [Storage and Data](../architecture/storage-and-data.md)
- [Overview](../architecture/overview.md)
