# Security

How epigram protects access, secrets, data and spend, and what it leaves to you.

Every route needs an API key and has limits from the start. You do not turn security on; you turn parts of it off, by name, and `epigram check` reports each one.

> **Warning:** Guards lower the risk. They do not stop prompt injection or jailbreaks. See [Prompt injection](#prompt-injection).

The steps below give a client a key with its own limits, and take it back. They need a project from the `chat` template, see [Quickstart](../getting-started/quickstart.md).

## 1. Set the limits

Add a limits profile to `epigram.toml`:

```toml
[limits.partner]
requests_per_min = 30
tokens_per_min = 20000
budget_usd_per_day = 2.0
budget_usd_per_month = 20.0
```

## 2. Give each client its own key

```bash
epigram keys create --tenant acme --limits partner
```

```text
Created key for tenant "acme" (scope: api, limits: partner)
Key id: <key-id>
Key: <shown-once-key>
Store it now. It cannot be shown again.
```

A tenant is one customer or team. Send the key to the client over a private channel.

## 3. Check that a call without a key is refused

Start the app with `epigram dev`. In another terminal:

```bash
curl http://127.0.0.1:3000/chat \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "hi"}]}'
```

```text
{"error":{"code":"unauthorized","message":"missing API key","request_id":"<request-id>"}}
```

## 4. Revoke a key

`epigram keys list` shows the key ids, never the keys. When a key leaks or a client leaves:

```bash
epigram keys revoke <key-id>
```

```text
Revoked key <key-id>
```

A request with that key now gets 401 with the message "API key revoked". A running server can take up to 1 second to notice.

## 5. Review the project before a release

```bash
epigram check --profile prod
epigram doctor
```

`epigram check` reports each part that was turned off ([F801](../api-reference/diagnostics.md#f801)) and weakened guards ([F806](../api-reference/diagnostics.md#f806)). `epigram doctor` checks key variables, models and storage. Then go through the [deploy checklist](#deploy-checklist).

## Policy pack

epigram applies one policy pack to every route, AI or plain:

| Part | Setting | On failure |
|---|---|---|
| Auth (`api` key) | `epigram keys create` | `unauthorized` (401) |
| Body size | `max_body_bytes` in `[server]` | `invalid_request` (422) |
| Input caps | `max_messages`, `max_input_tokens` in `[policy]` | `input_too_large` (413) |
| Output cap | `max_output_tokens` in `[policy]` | lowered, not rejected |
| Rate limits | `[limits.<profile>]` | `rate_limited` (429) |
| Budgets | `[limits.<profile>]` | `budget_exceeded` (402) |
| Request timeout | `request_timeout_s` in `[policy]` | `request_timeout` (504) |

The values are tuned in [`[policy]`](../api-reference/configuration.md#policy).

### Where each part applies

| Where | What applies |
|---|---|
| Plain route (`get`, `post` and similar) | Auth, body size (when the handler takes a body), `requests_per_min` and the request timeout |
| AI route (`@chat`, `@generate`, `@embed`, `@predict`) | Everything, checked once per request before the handler runs |
| Each `ctx.models[name]` call, on any route | Input caps, output cap, `tokens_per_min` and a budget reservation. The cost is recorded against the caller's key |

A refused `ctx.models[name]` call has the same error codes as an AI route. A handler that does not catch the error returns it to the client. On an AI route, a `ctx.models` stream that the handler returns as its response is checked and accounted once, as the request itself.

The request timeout counts from the start of the request and covers auth and reading the body too, so a client that sends its body slowly gets `request_timeout` (504).

### Turn a part off

A route turns off a part only with an explicit option, on the route decorator or with `@epigram.policy(...)` on a plain handler:

| Option | Turns off |
|---|---|
| `unsafe_public` | The API key |
| `unsafe_no_limits` | The request rate limit, and the token rate limit of every `ctx.models` call |
| `unsafe_no_budget` | The budget check, and the reservations of every `ctx.models` call. Cost is still recorded |
| `unsafe_no_timeout` | The request timeout |
| `unsafe_no_guard` | The default [guards](guardrails.md#what-runs-by-default) |
| `unsafe_client_system` | The refusal of system messages from clients |

See [Policy opt-outs](../api-reference/decorators.md#policy-opt-outs). Opt-outs stay visible: epigram logs a warning for each one at startup, and `epigram check` reports each as warning [F801](../api-reference/diagnostics.md#f801).

### Public routes

> **Warning:** An `unsafe_public` route has no key and no tenant. All anonymous callers share one rate limit and one budget per route. Keep such routes cheap and narrow.

The shared limits cover the model calls a plain handler makes through `ctx.models` too. They use the identity `public:<METHOD> <path>` on the `default` limits profile. This identity is not an API key and can never authenticate.

The spend is stored under that identity in `public_usage_daily`, apart from key usage, so the shared budget survives a restart. `epigram costs` does not include it.

## API keys and tenants

Each key belongs to one tenant and one limits profile, and has a scope:

| Scope | Use |
|---|---|
| `api` (default) | Normal calls |
| `approve` | Reading [agent runs](tools-and-agents.md#approve-a-change), and approving or rejecting what they want to change. Your routes refuse it with `forbidden` (403) |
| `admin` | Everything above, and `/metrics`. A key with the `api` scope gets `forbidden` (403) there |

- **Storage.** epigram stores only a SHA-256 hash of each key, compares in constant time, and shows the plain key once at creation.
- **Revoking.** It takes effect immediately in the process that revokes the key. A server caches each key lookup for 1 second (decision A23). So when another process revokes the key, such as `epigram keys revoke` or `epigram purge`, a running server may still accept it for up to 1 second.
- **Dev key.** In the `dev` profile one admin key is created on first start.

## Rate limits and budgets

Set them per profile in [`[limits.<profile>]`](../api-reference/configuration.md#limitsprofile), as in step 1.

| Limit | What is charged | Over the limit |
|---|---|---|
| `requests_per_min` | One per request, on AI and plain routes | `rate_limited` (429) with `Retry-After` |
| `tokens_per_min` | Every call of a language model: an estimate first (input plus output cap), then corrected with real usage | `rate_limited` (429) |
| `budget_usd_per_day`, `budget_usd_per_month` | Every model call: its worst-case cost is reserved first, then replaced by the real cost | `budget_exceeded` (402) |

The two rate limits are token buckets per key: they allow short bursts and refill at a steady rate.

> **Warning:** Rate limits and budgets are per process. epigram is single node. If you run several replicas, each has its own counters, so the real limit is multiplied by the replica count until a shared store is added later (seam C3).

### How a budget reservation works

Before a model call runs, epigram reserves its worst case. A call is refused when these three together would pass the daily or monthly budget:

1. the spend so far,
2. the reservations of calls still running,
3. the call's own worst case.

So 20 parallel calls against a budget that fits 5 worst cases let at most 5 through. The error message shows the three amounts. When the call ends, the reservation is released and the real cost recorded.

| Model priced | Worst case |
|---|---|
| Per token | The estimated input plus the output cap, at the prices of the priciest model in the fallback chain |
| Per call | The price |
| Per unit | `price_per_unit` times `max_units_per_call` (default 1 unit) |

- **Output cap.** `max_tokens` of the call, or the model's default, capped by `[policy] max_output_tokens`.
- **Input estimate.** It counts what is really sent: the messages, the `system` text, blocks of `ctx.untrusted` with their instruction, and what a `schema` adds.

Refusal is the only mode (decision R5). A call near the limit can be refused although its real cost would fit: lower `max_tokens` to reserve less. The input is an estimate (`chars_per_token`), so billed usage can differ from the reservation: spend can pass a budget by the error of the estimates of the calls in progress. Reservations are held in memory, per process.

### Several model calls in one request

An AI route reserves the worst case of one call before your handler runs, so a request over budget is refused early. The first `ctx.model` call uses that reservation and adds to it when it needs more, for example for a long `system` text.

Every further call reserves for itself and is charged for itself. That includes one that runs at the same time, one whose answer you throw away, and one made by a background task after the response. So a handler can get `budget_exceeded` or `rate_limited` from its second call after the first one was paid for. When many requests with several calls start together near the limit, most of them can be refused this way.

### What a call that does not finish costs

| What happens | What is charged |
|---|---|
| The call is cancelled while the model works on it: a timeout in the handler, `timeout_ms` of the classifier, the request timeout, a client that leaves, a shutdown | Charged, as the provider may already bill it |
| The call fails after it produced text | Charged in the same way |
| The call fails before that | Nothing |
| A stream is never read | Nothing. It calls no model |

A stream that the handler stops reading without closing is closed when the request ends, so its reservation never outlives the request.

The charge is the estimated input and the text it had produced. For a model priced per call it is the price of one call, and for a model priced per unit it is `max_units_per_call` units.

> **Warning:** A provider call that epigram gives up on because of the provider's own `timeout_s`, before the first token, is recorded as free, although the provider may have received the request and may bill it. Watch the provider's invoice when you see many `timeout` errors.

## Secrets

Provider keys come only from environment variables named in `epigram.toml`. epigram never logs them and redacts them from errors and traces. Never put a key in `epigram.toml`, in code or in a prompt. If a key leaks, rotate it at the provider.

- **An empty or missing key variable** fails the request. It is not retried on another provider, and `epigram doctor` reports it.
- **Provider errors.** An upstream can echo the request, personal data included. epigram keeps at most the first 300 characters of an error body for the server log, after masking the tenant key and running every PII detector over it. If the scanner fails, the body is dropped. Clients never see it: they get `upstream_unavailable`.

## Tenant keys and personal data

Tenants can bring their own provider key. Stored keys are encrypted with AES-256-GCM under a master key from `EPIGRAM_MASTER_KEY`, bound to the tenant and provider, never logged, returned or put in traces, and listed by fingerprint only. A model with `key_source = "tenant"` never falls back to the app key.

> **Warning:** epigram never stores the master key. If you lose it, every stored tenant key is unrecoverable and tenants must store their keys again. Keep a copy in your secret manager. See [Tenant Keys (BYOK)](byok.md#rotate-the-master-key) for rotation.

Keep personal data and keys out of code and fixtures:

| Check | Finds |
|---|---|
| `epigram check`, [F506](../api-reference/diagnostics.md#f506) | Literals that look like personal data |
| `epigram check`, [F507](../api-reference/diagnostics.md#f507) | App code that reads a provider key variable directly |
| `epigram pii scan <file>` | Supported formats in a file. Prints kinds and offsets only |

The agent kits ask before `epigram purge`, `epigram deploy` and `epigram byok set`, `delete` and `rewrap`, and those commands are never MCP tools.

## Data isolation

| Data | Separated by |
|---|---|
| Response cache | Tenant, unless you set `per_tenant=False` ([F804](../api-reference/diagnostics.md#f804)). See [Caching](caching.md#tenant-isolation) |
| Prefix cache of the local engine | Tenant, unless you set `shared_prefix = true` |
| Usage rows and rate limits | API key |
| Logs | Carry the tenant id |
| Agent runs | Tenant. Another tenant's run id is 404 |
| RAG indexes (planned, M6b) | Tenant |

Lookups never cross tenants, by construction.

## Input validation

Checks run in this order, so that an oversized request is refused before any processing:

1. **Body size.** `max_body_bytes` (default 1 MiB) is enforced before parsing.
2. **Shape.** A bad body or path parameter is `invalid_request` (422).
3. **Input caps.** Too many messages or too much input text is `input_too_large` (413), before rate limits are charged.
4. **Rate limit.**
5. **Input guards.** `@guard.input` adds a per-route `max_chars`, blocklists, PII and injection checks. A request they block still counts against the rate limit. See [Guardrails](guardrails.md).

Roles in a `@chat` request:

- A `system` message is refused (422), so a client cannot replace your system prompt.
- Messages with the role `assistant` are accepted. They are the history the client sends, so do not trust what they say.

Chat prompts for local models never let message text become control tokens. `epigram-core` takes explicit lengths and its parsers are fuzzed.

## Guards

By default every `@chat`, `@generate` and `@predict` route:

- removes hidden characters from the input,
- records known injection wording, without blocking it,
- removes image addresses and control characters from the answer,
- masks provider keys in the answer, also while streaming.

Blocking, masking other personal data, a safety model and checking the shape of an answer are opt-in, per route or in `[guard]`: see [Guardrails](guardrails.md). A scanner error fails closed.

## Dev-only surfaces

epigram Studio (`/_epigram`) and the dev auto-key exist only in the dev profile.

> **Warning:** Studio puts the dev admin key into its page, so any user account on the same machine that can reach the dev server's port can read that key. Use the dev profile only on a machine whose local users you trust.

Studio also:

- answers only loopback clients and loopback `Host` headers,
- refuses requests that carry a reverse-proxy header (`Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host`, `X-Real-IP` or `Via`),
- forbids framing, and never returns key hashes.

The dev key file `epigram-data/dev-key.txt` is written with mode 0600. See [epigram Studio](../studio/introduction.md).

## Prompt injection

Text that a model reads can change what it does: a message from a user, or a document, web page or email that somebody else wrote.

> **Warning:** Guards lower the risk. They do not stop prompt injection or jailbreaks. Build the app so that a model that follows hostile text cannot do much harm.

What you control, most effective first:

- Give a route only the data and actions its caller may have. Check permissions in your own code, never in the prompt.
- Never place secrets or other tenants' data in a prompt.
- Mark every tool that changes data with `writes=True`. A person then [approves each call](tools-and-agents.md#approve-a-change). The key that started a run cannot approve it.
- Treat model output as untrusted input in your own app: escape it, and do not run it.
- Pass documents, web pages and emails through [`ctx.untrusted`](guardrails.md#untrusted-text). Epigram does this for tool results in an agent run.
- Keep `images = "strip"`, and list only hosts you control in `link_hosts`. See [Links and images in answers](guardrails.md#links-and-images-in-answers).
- Turn on `injection = "block"` after a time in [observe mode](guardrails.md#observe-first-then-enforce). It stops known wording only: see [How well the checks work](guardrails.md#how-well-the-checks-work).
- Give each route the smallest list of tools, and check in the tool that the caller may touch the object. See [Tools and Agents](tools-and-agents.md#stay-safe).

## Webhooks

Job webhooks are sent only to endpoints declared in `epigram.toml` and chosen by name, never to a URL from a request. They are signed with HMAC-SHA256 and a timestamp (`Epigram-Signature`). Verify both and reject old timestamps. See [Verify the signature](jobs-and-batch.md#verify-the-signature).

## Privacy

- **Logs.** `log_prompts` defaults to `"redacted"`, and a request that a guard flagged keeps no text in the logs. Redaction finds supported formats only: see [What redaction misses](observability.md#what-redaction-misses).
- **Safety model.** A hosted one gets the text of every request it checks ([F805](../api-reference/diagnostics.md#f805)). A local one keeps it in the process.
- **Agent runs.** While a run is open, its conversation, arguments and tool results are in `metadata.db` unredacted, also with `log_prompts = "off"`. When it ends, `log_prompts` applies to them. A run that waits for a review stays open until somebody decides. See [What is recorded](tools-and-agents.md#what-is-recorded).
- **Dev recorder.** The `dev` profile also stores final prompts, errors and log lines in `epigram-data/dev-recorder.db`. It follows `log_prompts` and hides secrets. No other profile has it. See [The dev recorder](observability.md#the-dev-recorder).
- **Retention.** Old log segments and finished agent runs are deleted.
- **Deletion requests.** `epigram purge --tenant <id>` removes a tenant's events (traces included), agent runs and stored provider keys, deletes the dev recorder file and revokes its API keys. It runs offline, while no server uses the data directory.
- **Telemetry.** epigram sends none.

## Deploy checklist

1. Run behind a TLS-terminating proxy. epigram does not manage certificates.
2. Pass provider keys as environment variables.
3. Set per-key limits and a daily budget.
4. Run `epigram check --profile prod` and review every F801 opt-out.
5. Keep `epigram-data/` on a protected volume and back it up.
6. Mount `models/` at run time. Weights are not baked into images.
7. Run `epigram doctor` before each deploy.
8. Keep the admin and metrics endpoints private, with a rule in the proxy.

`epigram deploy` puts the app on your own server with safe defaults: an unprivileged container, a port that only the server itself can reach, and secrets in a private file that never appear in the image, on a command line or in output. Anyone who can use Docker on that server can read those secrets and become root there. See [Deploy to your server](deploy.md#how-secrets-move).

## Limits and gotchas

- A stolen key works until you revoke it. Use one key per client so you can revoke narrowly.

## Related

- [guard and cache](../api-reference/guard-and-cache.md)
- [epigram.toml](../api-reference/configuration.md)
- [CLI](../api-reference/cli.md)
- [Errors and HTTP](../api-reference/errors-and-http.md)
- [Storage and Data](../architecture/storage-and-data.md)
- [Overview](../architecture/overview.md)
