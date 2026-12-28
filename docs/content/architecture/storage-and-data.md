# Storage and Data

epigram keeps metadata in SQLite and request history in an append-only event log, both in one folder.

## Layout

The folder is set by `[storage].path` in [epigram.toml](../api-reference/configuration.md).

```text
epigram-data/
  metadata.db         SQLite (WAL mode): tenants, api_keys, usage_daily, tenant_secrets, cache_entries, jobs, webhook_deliveries, runs
  events/             evlog segments (64 MiB files)
  dev-key.txt         dev profile only: the dev admin key, file mode 0600
  dev-recorder.db     dev profile only: what Studio shows beyond the event log, file mode 0600
  .lock               data directory lock (holder's role and pid, see Data directory lock below)
```

WAL (write-ahead log) mode lets SQLite readers and one writer work at the same time and makes commits crash-safe. Model weights live outside this folder, in `models/`, and are never copied into images (seam C7). Storage is accessed through interfaces (`MetadataStore`, `EventSink`) so Postgres or object storage can replace it later (seam C2). See [Portability and Seams](../contributing/ecosystem.md).

## SQLite tables

| Table | Holds |
|---|---|
| [`tenants`](#keys-and-tenants) | Tenants |
| [`api_keys`](#keys-and-tenants) | API keys, as hashes |
| [`tenant_secrets`](#keys-and-tenants) | Tenants' own provider keys, encrypted |
| [`usage_daily`](#usage) | Usage and cost per key, day, model, route and key source |
| [`public_usage_daily`](#usage) | The same for `unsafe_public` routes |
| [`cache_entries`](#cache-and-jobs) | The exact response cache |
| [`jobs`](#cache-and-jobs) | Background jobs |
| [`webhook_deliveries`](#cache-and-jobs) | Notifications about finished jobs |
| [`runs`](#agent-runs) | Agent runs, with their conversation |
| [`run_calls`](#agent-runs) | The tool calls of agent runs |
| [`prompt_versions`](#prompts-and-feedback) | One row per prompt version seen at startup |
| [`feedback`](#prompts-and-feedback) | One row per answer rated |
| `schema_version` | The number of the last migration, in the column `version` |

Eval runs have no table: `epigram eval` writes each run as a JSON file under `[eval] results_dir` (default `.epigram/evals`). See [Prompts, Evals and Feedback](../guides/prompts-evals-feedback.md#results-file). A route suite's requests are recorded like any request on that route. A prompt suite's model calls are recorded as route `eval:<suite>`.

### Keys and tenants

| Table | Columns | Key |
|---|---|---|
| `tenants` | id, name, created_at | id |
| `api_keys` | id, tenant_id, key_hash (SHA-256), prefix, scope, limits_profile, created_at, revoked_at, dev (1 for the admin key that `epigram dev` makes) | id. Unique: key_hash |
| `tenant_secrets` | tenant_id, provider, master_key_id, nonce, ciphertext, fingerprint, created_at, updated_at | tenant_id, provider |

- `tenant_secrets` is AES-256-GCM encrypted. See [Tenant Keys (BYOK)](../guides/byok.md).
- API key lookups are cached for 1 second per process. See [Security](../guides/security.md) for what that means for revokes.

### Usage

| Table | Columns | Key |
|---|---|---|
| `usage_daily` | key_id, day, model, route, key_source, requests, tokens_in, tokens_out, cost_usd, units, cache_hits, saved_usd | key_id, day, model, route, key_source |
| `public_usage_daily` | The same columns | The same |

`epigram costs` reads `usage_daily`.

**`public_usage_daily`** is for `unsafe_public` routes. Its key_id is the shared identity `public:<METHOD> <path>`, so the route's budget survives a restart. This is not an API key: the table has no key hash and no link to `api_keys`, so no bearer token can match it. `epigram costs` does not read it.

**Usage rows are batched** (decision A23). The server adds each request's usage to an in-memory batch. It writes the batch in one transaction at most 250 ms later, and when it shuts down (after the drain).

- Budget checks and in-process reports (Studio) include rows not yet written.
- `epigram costs` in another process sees a request's usage up to 250 ms after it finished.
- If the process crashes, the usage of the last 250 ms can be lost from `usage_daily`. The event log stays the crash-safe record of every request (key, route, model, tokens, cost, key source), and usage can be rebuilt from it. epigram has no rebuild command yet.

### Cache and jobs

| Table | Columns | Key |
|---|---|---|
| `cache_entries` | scope, key (SHA-256, 32 bytes), value, size, created_at, expires_at, last_used_at | scope, key |
| `jobs` | id, tenant_id, key_id, name, state, attempt, payload, payload_sha256, idempotency_key, webhook, checkpoint, done, total, error, lease_owner, lease_expires, lease_s, run_after, recoveries, created_at, updated_at, finished_at | id. Unique: tenant_id, name, idempotency_key |
| `webhook_deliveries` | id, job_id, tenant_id, webhook, body, state (`pending`, `delivered`, `failed`), attempts, next_attempt, last_error, created_at, updated_at, finished_at | id. Unique: job_id, webhook |

What they hold about people:

- **`cache_entries`**: `key` is a hash and `scope` is the tenant id (or `shared` and `public`), so the table holds no prompt text. But `value` holds the answer as the client got it, after the output guards. See [Caching](../guides/caching.md).
- **`jobs`**: `payload` is the validated request body as JSON and may contain personal data. epigram never logs or returns it, and the `epigram jobs` command and the job status endpoint never show it. See [Jobs and Batch](../guides/jobs-and-batch.md).
- **`webhook_deliveries`**: `body` holds the notification body, which carries no payload or error text.

Finished jobs and deliveries are pruned after `[jobs] keep_finished_days`.

### Agent runs

| Table | Columns | Key |
|---|---|---|
| `runs` | id, tenant_id, key_id, route, model, state, reason, history, options, tools, steps, max_steps, cost_usd, max_cost_usd, answer, created_at, updated_at, expires_at, finished_at | id |
| `run_calls` | id, run_id, step, position, model_id, tool, writes, arguments, status, result, decided_by, decided_at, started_at, finished_at | id. Unique: run_id, step, position |

- **Personal data.** `history` holds the conversation and the tool results as versioned JSON, and `run_calls` holds arguments and results. An open run keeps them unredacted, because it needs them to go on.
- **When a run ends**, the transaction that writes the end state also applies `log_prompts` to `history`, `options`, `answer`, `arguments` and `result`: `"off"` deletes the text, `"redacted"` masks it, `"full"` keeps it. A crash before the commit leaves the run open, and it ends again later. A tool that finishes after its run ended has its result treated the same way. Replaced text is overwritten in the database file; the write-ahead log can hold old pages until SQLite reuses it.
- **Order.** A turn and its calls are saved before a tool runs, and a call is claimed before it starts. So a change is never started twice without a person's decision.
- **Deletion.** A run is deleted `[storage] log_retention_days` after it finished, or by `epigram purge`.

See [Tools and Agents](../guides/tools-and-agents.md#what-is-recorded).

### Prompts and feedback

| Table | Columns | Key |
|---|---|---|
| `prompt_versions` | name, version, sha256, recorded_at | name, version |
| `feedback` | tenant_id, request_id, key_id, score (`-1`, `0`, `1`), label, correction, created_at, updated_at | tenant_id, request_id |

`feedback.label` and `feedback.correction` are written by users. epigram stores them per `log_prompts`: PII-redacted by default, and with `"off"` no correction is stored. `epigram purge` deletes the tenant's rows.

See [Versions are immutable](../guides/prompts-evals-feedback.md#versions-are-immutable) and [Collect feedback](../guides/prompts-evals-feedback.md#collect-feedback).

### Migrations

Schema changes are numbered SQL migrations, tracked in `schema_version` and applied at startup:

| Migration | Adds |
|---|---|
| `0001_init.sql` | `schema_version`, `tenants`, `api_keys`, `usage_daily` |
| `0002_byok_usage.sql` | `tenant_secrets` and more columns in `usage_daily` |
| `0003_cache.sql` | `cache_entries` |
| `0004_jobs.sql` | `jobs` |
| `0005_webhooks.sql` | `webhook_deliveries` and `jobs.recoveries` |
| `0006_prompts.sql` | `prompt_versions` |
| `0007_feedback.sql` | `feedback` |
| `0008_public_usage.sql` | `public_usage_daily` |
| `0009_dev_key.sql` | The `dev` column of `api_keys` |
| `0010_runs.sql` | `runs` and `run_calls` |

### Writes and uniqueness

Usage updates are upserts in short transactions on one writer thread.

Uniqueness is enforced by database constraints, not by checking first and inserting after. This covers idempotency keys, prompt versions and key hashes. A check-then-insert has a race: two requests can both pass the check. A constraint makes the database refuse the second one.

## Event record

Each request writes one record to the event log (evlog), as JSON. The list with the meaning of each field is in [Observability](../guides/observability.md).

| Records of | Fields |
|---|---|
| Every route | `request_id`, `ts`, `tenant_id`, `key_id`, `route`, `method`, `status`, `error_code`, `latency_ms`, `trace` |
| AI routes, also | `model`, `ttft_ms`, `tokens_in`, `tokens_out`, `tokens_cached`, `cost_usd`, `finish_reason`, `cancelled`, `key_source`, `input`, `output`, `pii` |
| Guarded routes, also | `guard`: actions and counts, never values |
| `@cache` routes, also | `cache` |
| Routes with `prompt=`, also | `prompt`: the prompt version, such as `"support@v3"` |
| Requests routed to a canary, also | `canary: true`. `model` is then the canary entry that served it |

- `trace` holds the request's spans, with its `trace_id`.
- `input` and `output` are PII-redacted with the default `log_prompts = "redacted"`, raw with `"full"` and absent with `"off"`.
- `pii` is there when text was redacted: counts by kind, never values.
- There is no separate model version field. See [Models and Fallback](../guides/models-and-fallback.md#canary).

On disk, each record is `u32 len | u32 crc32c | u8 type | JSON`.

### Predict records

`@predict` records (see [Any Model](../guides/any-model.md)) carry the same fields plus:

| Field | Meaning |
|---|---|
| `units` | Billable units summed over the request's model calls (ONNX: input rows; `protocol = "http"`: `units_field`); 0 for per-call models |
| `input` | The parsed input model as JSON, every string redacted per `log_prompts`; absent with `"off"` |
| `output` | The answer as the client got it, after the output guards, stored the same way. Fields the answer leaves out are not stored |
| `media` | One `{"media_type", "size", "sha256"}` per `File` in the input; absent with `[storage] log_media = "off"` |

- **Numbers.** With `"redacted"`, a whole number of 9 or more digits in `input` is checked too, and stored as a placeholder when it is personal data.
- **Files.** With `log_media = "meta"` (the default), a `File` inside `input` is stored as its media meta, with `"off"` as `null`. `media_type` is only `type/subtype`, or `null` when it holds personal data or a key.
- **Tensors.** A `Tensor` is stored as its `dtype` and `shape`. File bytes and tensor data are never written.
- **Usage.** `usage_daily` adds each request's `units` to its row next to `cost_usd`, which already includes per-call and per-unit prices.

## Segment log format

The log is a set of segment files. Segments are 64 MiB. Each holds length-prefixed records with a CRC-32C checksum. See [epigram-core (C++)](epigram-core.md) for the theory.

- **Retention:** whole segments older than `log_retention_days` are deleted. This is cheap, because no record is rewritten.
- **Crash safety:** if the process dies mid-write, the last record can be torn (half written). On recovery the checksum fails, and the torn record is dropped. Earlier records stay valid.

## Privacy

- API keys are stored as SHA-256 hashes. The plain key is shown once at creation.
- Each record also carries the request's trace, so retention and purge cover traces.
- `epigram purge --tenant <id>` deletes a tenant's data offline by rewriting event segments. See [Tenant purge](#tenant-purge) below.
- epigram sends no telemetry anywhere. Traces go to OpenTelemetry only when you configure it.

What `log_prompts` stores:

| Mode | Prompt and output text |
|---|---|
| `"off"` | None |
| `"redacted"` (default) | Personal data found by the PII scanner is replaced with typed placeholders (`<EMAIL>`, `<PHONE>` and so on) before writing |
| `"full"` | Raw text |

> **Warning:** `log_prompts = "full"` stores raw prompts and outputs, including any personal data. Use it only when you have a reason and a retention plan. See [Security](../guides/security.md).

> **Planned:** With `"redacted"`, a reservoir sample keeps a fixed-size uniform sample of full requests for review. How this sample is protected, and where it is stored, is to be decided.

## Data directory lock

One data directory serves one server process, because the event log has one writer. A lock enforces it: an exclusive `flock` on `<data>/.lock`.

| Command | Lock |
|---|---|
| `epigram dev`, `epigram run`, `epigram console` | Held while it runs |
| `epigram eval` | Held while it runs, so stop the server first |
| `epigram purge` | Held while it runs, so it refuses to start next to a server |
| `epigram logs`, `epigram costs`, `epigram keys list` and other read-only commands | None. They work while a server runs |

- **A second holder fails at once** with [F904](../api-reference/diagnostics.md#f904). It does not wait. The message names the holder (`server pid=<pid>`, `console pid=<pid>` or `purge pid=<pid>`, written into the lock file).
- **More workers are refused.** `epigram run --workers` above 1 fails too. Run more instances, each with its own data directory (ADR-002).
- **A crash leaves no stale lock.** The operating system drops the lock when the process exits.

The module is `epigram.storage.lock` (`acquire_server`, `acquire_exclusive`).

## Tenant purge

`epigram purge --tenant <id|name>` removes one tenant's data, for deletion requests. It runs offline: stop the server first.

| Data | What purge does |
|---|---|
| Event records (traces included, they live inside the records) | Every segment holding a record with the tenant's `tenant_id` is rewritten without it |
| Stored provider keys (`tenant_secrets`) | Deleted |
| Cache entries, jobs, webhook deliveries, feedback, agent runs | Deleted through purge hooks that their stores register. Cache entries of the `shared` and `public` scopes carry no tenant id and stay |
| Dev recorder file (`dev-recorder.db`) | The whole file is deleted, whichever tenant is purged |
| API keys | Revoked; the rows stay, they hold no personal content |
| `tenants` row | Kept, so a re-run finds the tenant |
| `usage_daily` | Kept: billing aggregates, no personal content |
| `public_usage_daily` | Kept: it belongs to no tenant |

### How a segment is rewritten

1. epigram writes the kept records to `<segment>.tmp`.
2. It flushes the file to disk (`F_FULLFSYNC` on macOS).
3. It renames the file over the old segment.
4. It flushes the directory.

A crash at any step leaves either the old segment or the new one, never a half-written segment. A leftover `.tmp` file is ignored by readers and deleted by the next purge or the next server start. Re-running an interrupted purge finishes it. The new segment keeps the old file's modification time, so retention still deletes it on schedule.

### How the result is checked

After the rewrite, purge scans every segment for the tenant id's bytes.

| Found | Result |
|---|---|
| The tenant id, or a segment that could not be rewritten | [F901](../api-reference/diagnostics.md#f901), exit code 1 |
| A segment with mid-file corruption | Left unchanged and reported as [F903](../api-reference/diagnostics.md#f903). If it holds the tenant's data, F901 follows |
| A torn last record (from a crashed server) | Dropped by the rewrite, as server recovery would drop it |

### Purge hooks

Other stores that keep per-tenant rows register a hook with `register_purge_hook(name, hook)` in `epigram.storage.lock`, from a module inside `epigram.storage`. The hook is `async (data_dir, tenant_id, *, dry_run) -> int`; `name` is its key in the output.

## Dev recorder file

In the `dev` profile only, `dev-recorder.db` keeps the final prompts, errors, log lines and cache misses that the event log does not hold. See [The dev recorder](../guides/observability.md#the-dev-recorder) for what is in it. In every other profile the module is not imported and the file is not created.

| Table | Content |
|---|---|
| `entries` | One row per model call, error, log line or cache miss, with the request, run and job id |
| `error_groups` | How often each error happened, and when first and last |
| `links` | Which request, run or job started which other one |
| `meta` | The `log_prompts` mode the file was written with |

How it is written:

1. A request collects its entries in memory.
2. After the response, when every guard has decided, they go to a queue of at most 5,000 entries or 32 million characters. When it is full, entries are dropped and counted.
3. A background thread hides secrets, applies `log_prompts` and writes them.

If the recorder fails, for example because the disk is full, it logs one warning and stops until the next restart. Requests go on as before.

The data is disposable, so epigram starts a new, empty file instead of migrating or repairing it:

- when the file has another schema version,
- when it is damaged,
- when `log_prompts` is stricter than the mode it was written with,
- when you deleted it while the server runs.

The file cleans itself when it is opened and while it is written: entries older than 7 days go (or `log_retention_days`, if that is shorter), and the oldest ones go when it reaches 64 MiB. Of the same error, the last 50 occurrences are kept and all are counted. SQLite's `-wal` and `-shm` files next to it add a few MiB while the server runs.

Purge deletes the file as a whole. Log lines and errors outside of a request carry no tenant id, so deleting only one tenant's rows could leave some of its text behind.

## Cache persistence

The exact response cache from [`@cache`](../guides/caching.md) is stored in `cache_entries` in `metadata.db`, so it warms from disk after a restart. Entries expire at their TTL and are evicted least recently used above `[cache] max_bytes`. A semantic cache is **Planned** (M6b). The local engine's prefix cache lives in memory and is not persisted. It is scoped per tenant unless `shared_prefix = true`.

## Related

- [Observability](../guides/observability.md)
- [Request Lifecycle](request-lifecycle.md)
