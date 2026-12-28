# Manage

The Manage pages of [epigram Studio](introduction.md) show your models, create and revoke keys, and say what your app costs.

## Models

The configured models, with provider, calls and p95 latency. Pick one:

| Part | Shows |
|---|---|
| Top | Whether it is loaded (with the error if it is not), calls, latency p50 and p95, median time to first token, tokens in and out |
| **Traffic** | Calls per second now, mean latency, outcomes, and queue wait and batch size where the engine reports them |
| **Test** | One short call to the model, see below |
| **Settings** | Provider, the name of the key variable and whether it is set, fallback order, price, canary, model file and its size, context size |
| **Engine** | Local and ONNX models: active and queued requests, speed in tokens per second, tokens generated, the prefix cache, engine runs |

- Everything counts from the start of the app and starts again when it restarts. The page refreshes every 2 seconds.
- Calls of jobs and evals count too.
- p50, p95 and the time to first token are estimated from ranges of time, so Studio shows an upper limit such as **under 250 ms**. The mean is exact.
- Studio does not show how much memory a model uses, because the engine does not report it. The file size is a lower limit for a local model.
- Studio never shows a provider key, only the name of its variable.

### Test a model

- **Language model:** send one prompt. The answer is cut after 128 tokens.
- **Embedding model** (`embedding = true`): enter two texts and see how similar they are. 1 means the same direction, which stands for the same meaning.
- **Predict model:** its inputs are typed, so test it in the [Playground](build.md#playground), on its route.

A test goes straight to the model. No guard looks at it, it is not in Logs or Usage, and no budget counts it. When the model or one of its fallbacks is hosted, Studio asks first, because the provider bills the call.

### Canary

The **Canary** tab lists each model that has a `canary` (see [Models and Fallback](../guides/models-and-fallback.md#canary)), with the numbers of [`epigram canary status`](../api-reference/cli.md#epigram-canary-status): the configured weight and the real share of requests, and for both versions the requests, error rate, p95 latency and mean feedback score.

Studio changes nothing. A note says which keys to change in `epigram.toml` to promote the canary or roll it back.

## Keys

Keys has two tabs: **API keys** and **Tenant provider keys**.

### API keys

Every key with its tenant, status, prefix, scope and limits profile, active keys first. Search the list by any of these except the status.

To create a key:

1. Click **Create key**, here or in search.
2. Enter a tenant name. The tenant is created when it does not exist.
3. Pick a scope. The form says what each one can do, and the table below lists them.
4. Pick a limits profile, one of the `[limits.<name>]` tables in `epigram.toml`.
5. Click **Create key**, then **Copy key**. The plain key is shown this one time. **Done** removes it from the page.

| Scope | Can do |
|---|---|
| `api` | Call your routes, and read the agent runs of its tenant |
| `approve` | Read the agent runs of its tenant, and approve or reject the calls that wait. Your routes refuse it |
| `admin` | Everything above, and read `/metrics` |

The key that started a run cannot approve it, whatever its scope. See [Approve a change](../guides/tools-and-agents.md#approve-a-change).

To revoke a key, click the bin at the end of its row and confirm. The key ends at once: requests that use it fail with `401`. If you revoke the dev key, the Playground stops working until you restart `epigram dev`.

### Tenant provider keys

The provider keys that tenants brought themselves ([BYOK](../guides/byok.md)): tenant, provider, fingerprint (`sha256:` plus 8 hex characters), master key ID and the last update, plus the models that use tenant keys.

Studio never decrypts or shows a key, and listing needs no master key. Store and delete keys with `epigram byok`.

## Usage

What your app used and what it cost, from the usage store, the same numbers as [`epigram costs`](../api-reference/cli.md). Pick today, the last 7 or the last 30 days with the calendar button at the top right. Days are in UTC, and today is one of the 7 or 30.

- **Group by** in the side pane splits the numbers by route, model, key or tenant.
- The lines under the four totals have one point per day of the period. **Today** has no lines.
- **Share by** shows the 8 largest as bars. Switch between cost, calls and tokens.
- **Usage by** has every row with its calls, tokens and cost. Each answer of a model is a call, and so is one from the cache, so one request of an agent can count several times. For routes and models, **Latest requests** draws the requests Studio has loaded.
- **Budgets** shows what each key spent today and this month against its limits profile, the closest to the limit first. A bar turns red when the budget is reached. A call is refused with `402 budget_exceeded` as soon as its worst-case cost would pass the budget, which can happen before the bar is full. See [Security](../guides/security.md).
- **Most expensive requests** lists single requests, so you can open the one that cost too much. It covers the requests Studio has loaded, not the whole period.
- The download button saves the rows as CSV.
- Requests without a key, to routes with `unsafe_public`, are not in the totals. They are in the table `public_usage_daily` of `epigram-data/metadata.db`.

## Next steps

- [Monitor](monitor.md) shows what each request did.
- [Models and Fallback](../guides/models-and-fallback.md) explains the model chain Studio shows.
- [Security](../guides/security.md#rate-limits-and-budgets) explains limits and budgets.
