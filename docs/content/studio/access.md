# Access and API

Who can open [epigram Studio](introduction.md), and the local JSON API behind it.

## Where it is served

Studio is a development tool, so it is closed by default. A request must pass every check below, otherwise it gets `404 not_found`.

| Check | Rule |
|---|---|
| Profile | Only `dev`. In `prod` and every other profile, `/_epigram` and `/_epigram/api/*` do not exist |
| Client address | Only loopback (`127.0.0.1` or `::1`), even when you bind the server to `0.0.0.0` |
| `Host` header | Must name `localhost` or a loopback address |
| Proxy headers | None of `Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host`, `X-Real-IP` and `Via` |

Why the last two:

- **`Host` header.** It blocks pages on other websites from reaching Studio through DNS rebinding. If you open the app under another host name that points to your machine, Studio answers `404`.
- **Proxy headers.** A proxy or tunnel on your machine, such as nginx or ngrok, connects from loopback. Without this check it would hand Studio and the dev admin key to remote clients. Open Studio directly, not through a proxy.

Three more protections:

- **No framing.** Every response carries `X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'`, so no other page can show Studio in a frame.
- **Changes need a header.** Every `POST` also needs the `X-Epigram-Studio` header. The page sends it, and a page on another site cannot.
- **No key hashes.** Studio never reads or returns them. A key's plain text is shown once, when you create it.

> **Warning:** Studio is guarded against other machines and other websites, not against other user accounts on the same machine. Any local user who can connect to the dev server's port can open `/_epigram` and read the dev admin key from the page. Run `epigram dev` only on a machine where you trust every local user, and never use the dev profile on a shared host.

## The dev admin key

The server puts the dev admin key into the page, so the browser never asks you for one.

There is no key to put in when `epigram-data/dev-key.txt` is missing, or its key was revoked, while another admin key exists. The Playground then tells you so. To get a new key:

1. Delete `epigram-data/dev-key.txt` if it is still there.
2. Revoke the old admin keys, on the [Keys](manage.md#keys) page or with `epigram keys revoke`.
3. Restart `epigram dev`.

## API

The page is a client of a small JSON API with the same checks as the page. Call it with `curl` from your machine, for a script or an AI coding agent:

```bash
curl -s http://127.0.0.1:3000/_epigram/api/routes
```

All paths below start with `/_epigram/api`.

| Endpoint | Returns |
|---|---|
| `GET /routes` | [Routes](#routes) of the app |
| `GET /routes/detail?method=&path=` | How [one route](#routes) is set up |
| `GET /keys` | [Keys](#keys) and the names of the limits profiles |
| `POST /keys` | A new key, once, with status `201` |
| `POST /keys/{id}/revoke` | Revokes a key. `404` when it is unknown or already revoked |
| `GET /costs?by=&days=` | Usage rows with requests, tokens and cost in USD |
| `GET /budgets` | [Spend against budgets](#budgets), for keys that are not revoked |
| `GET /logs?after=&route=&status=&failed=1&request_id=&q=` | [Request records](#logs) and a cursor. `q` searches them |
| `GET /requests/{id}` | [Everything](#requests) a request, an agent run or a job did, oldest first |
| `GET /requests/{id}/case` | What of a request fits in [an eval case](#eval-cases), and the suites it can go into |
| `GET /errors` | Exceptions [grouped by cause](#errors), the latest first, at most 100 |
| `GET /errors/{fingerprint}?occurrence=<id>` | One error with its stack and occurrences |
| `GET /runs` | [Agent runs](#runs), those that wait for a decision first, at most 100 |
| `GET /runs/{id}` | One run with its tool calls |
| `GET /runs/{id}/steps` | What the run did in order, without any text |
| `POST /runs/{id}/approve`, `POST /runs/{id}/reject` | Decides on one call and returns the run. `409` when the call no longer waits |
| `GET /jobs?state=&name=` | [Jobs](#jobs), newest first, at most 100, the jobs in the code and the worker |
| `GET /jobs/{id}` | One job, without the values of its payload |
| `POST /jobs/{id}/cancel` | Cancels a job and returns it |
| `POST /jobs/{id}/again` | Starts a new job with the same payload, with status `202` |
| `GET /webhooks?state=` | [Webhook](#webhooks) endpoints and deliveries, newest first, at most 100 |
| `GET /webhooks/{id}` | One delivery, without its body |
| `GET /models` | Configured models. For local models also the engine info and stats |
| `POST /models/{name}/test` | One short [test call](#models). `409` for a hosted model without `"paid": true` |
| `GET /perf` | [Speed and usage](#perf) per model |
| `GET /byok` | [Stored tenant keys](#byok), metadata only |
| `GET /prompts` | [Prompt versions](#prompts) as on disk |
| `GET /prompts/diff?old=<ref>&new=<ref>` | The [difference](#prompts) between two versions |
| `POST /prompts/render` | The [text](#prompts) of a version with its variables filled in. Calls no model |
| `GET /evals/suites` | The [suites](#evals) in `evals/` and the models to choose from |
| `POST /evals/plan` | Which models [a run](#evals) would call. Calls nothing |
| `POST /evals/start` | Starts [a run](#evals), with status `202`. `409` while another one is running |
| `GET /evals/current` | The run that is going on, or the last one since the server started |
| `POST /evals/cancel` | Stops the run. `409` when none is running |
| `GET /evals?suite=` | Stored [eval runs](#evals), newest first, at most 100 |
| `GET /evals/run?file=<name>` | One [results file](#evals) |
| `GET /evals/answers?file=<name>` | Its cases with the [answers](#eval-answers) of the candidate and the baseline |
| `GET /evals/diff?file=<name>&case=&repeat=` | The [difference](#eval-answers) between two answers |
| `POST /evals/case` | The text of [an eval case](#eval-cases). Writes no file |
| `GET /canary` | `{"canaries": [...]}`, the `data` of `epigram canary status --json` |
| `GET /database` | epigram's [tables](#database), columns and migrations |
| `GET /database/rows?table=&page=&sort=&desc=1&column=&contains=` | 50 [rows](#database) of a table, without the hidden columns |
| `GET /cache` | The [answer cache and the prefix cache](#cache) |
| `POST /cache/clear` | Deletes every stored answer |
| `POST /cache/remove` | Deletes one stored answer. `404` when it is gone |
| `GET /config` | The [settings in force](#config), versions and folders |
| `GET /folder` | The app folder, for links that open a file in your editor |

`by` is `tenant`, `key`, `model` or `route`. `days` is `7` or `30`, and for the costs also `0`, which is today in UTC. Today is one of the 7 or 30 days.

Errors use the usual [error contract](../api-reference/errors-and-http.md): `{"error": {"code", "message", "request_id"}}`.

The page also loads `studio.css`, its scripts (such as `shell.js`, and one file per page under `/_epigram/pages/`) and one font file under `/_epigram/fonts/`, behind the same checks. Nothing else in the package folder is served.

### Routes

Each route has `method`, `path`, `kind`, `models`, `file`, `line`, `prompt`, `tools` (each with `name` and `writes`), `cache` and `unsafe` (the options that turn a check off). Predict routes add `input_kind`, `input_schema`, `output_schema` and `max_body_bytes`.

The detail of a route has the same fields. Its `models` are objects with `name`, `provider`, `loaded` and `error`, and `cache` is `null` or `{ttl_s, per_tenant}`. It adds `handler`, `limits`, `guards` (`null`, or the lists `input` and `output`) and `notes`, each with a `code` or `null` and a `text`.

### Keys

```text
{"keys": [{id, prefix, tenant, scope, limits_profile, revoked, revoked_at}], "limits_profiles"}
```

`limits_profiles` names the `[limits.<name>]` tables in `epigram.toml`. To create a key, post `{"tenant", "scope", "limits_profile"}` (the scope is `api`, `admin` or `approve`) with the `X-Epigram-Studio` header.

### Budgets

```text
{"day", "month", "keys": [{id, prefix, tenant, scope, limits_profile, budget_usd_per_day,
  budget_usd_per_month, spent_today_usd, spent_month_usd}]}
```

Day and month are UTC.

### Logs

The answer holds the records after a cursor, and the new `cursor`. Send it back as `after=<segment:offset>` to read on. Without `after` you get the last 200 matches. `failed=1` keeps the requests that failed or were refused.

`matched` counts the matches and `failed` those of them that failed. Without `after` they cover the whole log, with it only the records of this answer.

A record where a guard check found something or could not run adds `guard_hits`, one row per side and check:

```text
[{side, check, action, mode, rules, score, version, ms, counts, source, guards}]
```

- Fields that do not apply are left out.
- `guards` has the numbers of the custom guards that acted.
- Records without `checks` give rows from their older fields.

### Requests

```text
{"id", "about": {id, kind, name, state}, "ts", "record", "route": {method, path, kind, file, line},
  "started_by", "started": [{id, kind, name, ts, started_by, state}], "steps": [{kind, ts, at_ms, owner, ...}],
  "text", "recorder", "recorded", "again": {body, why, masked}, "agent"}
```

- `kind` of a step is `in`, `guard`, `cache`, `model`, `tool`, `log`, `error`, `started`, `decision`, `out` or `span`. The other fields depend on it. `owner` is the ID of the request, run or job that did the step.
- `text` says how the text was stored: `off`, `redacted`, `full`, or `flagged` when a guard flagged the request. It is null when no text was stored.
- `again` has the body that repeats the request, or why there is none.
- `agent` is what **Copy for agent** copies, as Markdown. It is null for an agent run and a job.

### Errors

A row has `fingerprint`, `type`, `message`, `where`, `file`, `line`, `function`, `count`, `first_ts`, `last_ts`, `text`, and the IDs of the last request, run and job. One error is `{"error", "agent"}`: the row with `frames`, `causes` and `occurrences`, and what **Copy for agent** copies.

### Runs

```text
{"runs": [{run_id, tenant, route, model, state, reason, steps, max_steps, cost_usd, max_cost_usd,
  created_at, updated_at, finished_at, expires_at, open_tools}], "tools", "limit"}
```

`open_tools` names the tools that wait for a decision, and `tools` lists all tools of the app. One run also has `text` (the answer) and `calls`:

```text
[{id, step, tool, writes, arguments, status, decided_by, decided_at, left_unknown}]
```

To decide, post `{"call_id": "<call-id>", "status": "waiting"}` with the `X-Epigram-Studio` header. `status` is the one the person saw, `waiting` or `unknown`; a call with another status now is 409 `run_conflict`. The answers never hold the user's messages or what a tool returned.

### Jobs

```text
{"jobs": [{job_id, name, state, attempt, retries, progress, error, at, next_try, webhook, tenant, defined,
  created_at, updated_at, finished_at}], "limit", "counts", "lost",
  "defined": [{name, file, line, concurrency, retries, schema}], "worker": {running, active, workers}}
```

`at` is the file and line of the last error. `lost` names jobs that wait although no code defines them. One job adds `payload` (`bytes`, `fields`, `other_fields`, `items`), `webhook_delivery`, `delivery_id`, `recoveries` and `key_revoked`. Repeating a job is `422` while it has not ended, when its key is revoked, or when the payload no longer matches the code, and `404` when no code defines it.

### Webhooks

```text
{"deliveries": [{id, job_id, job, job_state, webhook, state, attempts, tries, next_try, error, configured, bytes,
  created_at, updated_at, finished_at}], "limit", "counts": {delivered, pending, failed, retry},
  "endpoints": [{name, host, secret_env, secret_set, jobs}], "keep_days", "sending", "has_jobs"}
```

- `state` is `delivered`, `pending` or `failed`. `retry` counts the pending ones that failed at least once.
- `error` is null or `{short, text, fix}`, in plain words. `bytes` is the size of the body, which is never sent.
- `host` is all that is sent of an address. `job` is null when the job is deleted.
- `sending` is `false` when no sender runs, for example because the code defines no job.

### Models

To test a model, post `{"texts": ["<prompt>"]}`, or two texts for an embedding model. The answer has `kind`, `text`, `similarity`, `dimensions`, `served_by`, `ms`, `tokens_in`, `tokens_out` and `cost_usd`. Vectors are not returned.

### Perf

Per model: `latency`, `ttft`, `queue` and `batch` (each `count`, `mean`, `mean_ms`, `p50_ms`, `p95_ms`: the upper end of a range), `tokens_in`, `tokens_out`, `outcomes` and the engine's `stats`.

### Byok

```text
{"models_using_tenant_keys", "secrets": [{tenant, tenant_id, provider, fingerprint, master_key_id,
  created_at, updated_at}]}
```

### Prompts

```text
{"prompts": [{ref, name, version, description, model, variables, sha256, file, status, recorded_at, text, routes}]}
```

`routes` lists the routes that select the version. A broken prompt file is `422`.

The diff returns `{old, new, same, diff, variables_added, variables_removed}`, as `epigram prompts diff --json`. An unknown version is `404`.

To fill in a version, post `{"ref", "values"}`. The answer is `{ref, text, chars, tokens, model, exact}`. `exact` is `false` when `tokens` is an estimate. A missing or undeclared variable is `422`.

### Evals

The list is `{"results_dir", "runs", "unreadable"}`, with the run summaries that `epigram_eval_results` returns. One run is `{"run": {...}}`, model outputs included. An unknown name or a path is `404`.

To plan a run, post `{"suite", "model", "prompt", "baseline", "repeats"}`. Only `suite` is required. The plan has `calls` (one row per model), `cases`, `notes`, `max_cost_usd` and `paid_calls`, the number of calls that can reach a hosted model. To start it, post the same fields, with `max_cost_usd` if you want another limit. When `paid_calls` is not 0, send that number as `confirm_calls`, otherwise the answer is `422`.

The current run is `{"job": {suite, state, done, total, cost_usd, started_at, finished_at, file, result, error, capped}}`, or `{"job": null}`. `state` is `running`, `done`, `cancelled` or `failed`. `capped` is `true` when the cost limit ended the run early.

### Eval cases

```text
{"why", "kind", "input", "left_out", "text", "masked", "answer", "model",
  "targets": [{suite, file, new, route, prompt, variables}]}
```

`why` is null, or the reason why the request cannot be a case: `no_route`, `kind` or `file`. `left_out` counts the other messages of the conversation.

To get the text, post `{"suite", "route" or "prompt", "model", "input" or "vars", "expect": [{scorer, value}]}`. `value` is always text, for `json_schema` the schema as JSON. The answer is `{file, new, place, text, problem, holds}`:

- `place` is `new` for a whole file, `end` for the end of a suite, `line` for a JSON-lines file, or `list` when the suite must change first.
- `problem` says why `epigram eval` would refuse it, or is null.
- `holds` names the kinds of personal data found in it.

### Eval answers

```text
{"file", "suite", "baseline", "notes", "cases": [{index, change, changed, input, vars,
  "candidate": {score, error, answers: [{text, score}]}, "baseline",
  "checks": [{label, scorer, value, score, baseline}]}]}
```

`change` is `better`, `worse` or null. `changed` is whether an answer differs, or null when that is not known. `answers` has one entry per repeat.

The difference is `{by, parts}`. `by` is `words` or `lines`, or null when the answers are too long. A part is `["=", text]`, `["-", text]` for the baseline only or `["+", text]` for the candidate only. `case` is the `index`, and `repeat` counts from 0.

### Database

```text
{"file", "bytes", "tables": [{name, rows, bytes, columns: [{name, type, pk, time, main, hidden}]}],
  "migrations": [{version, name, applied}]}
```

`hidden` is null, or the reason why the values are not sent. `main` is the place of the column in the list, or null. The rows endpoint returns `{table, columns, page, page_rows, rows, more, timed_out}`, and a row has a value for each column that is not hidden. Sorting or searching by a hidden column is `422`.

### Cache

```text
{"routes": [{route, hits, misses, saved_usd, options, not_keyed}],
  "misses": [{reason, not_stored, count, request_id, ts}],
  "entries": {count, bytes, limit, list: [{id, scope, tenant, model, size, saves_usd, created_at,
    last_used_at, expires_at, request_id, route}]},
  "max_bytes", "prefix": [{model, on, loaded, hits, misses, tokens_reused}]}
```

A row of `misses` has a `reason` (`no_entry`, `expired`, `lookup_failed` or `no_cache_key`), or says in `not_stored` why such an answer is never kept. `request_id` is the last one. To delete one entry, post its `id` and `created_at`. No answer text is ever sent.

### Config

```text
{"profile", "folder", "data_folder", "versions": [[name, version]],
  "settings": [{path, value, hidden, origin, file, line, env, env_set}]}
```

`origin` is `default`, `epigram.toml`, `profile` or `environment`. `hidden` is null, or the reason why `value` is not sent. `env` names the variable that set it. `env_set` is there only for a setting that names an environment variable.

## Next steps

- [Security](../guides/security.md) lists what is dev-only.
- [epigram mcp](../api-reference/mcp.md) gives an AI coding agent the same kind of data as tools.
