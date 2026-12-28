# Models and Fallback

How to configure models, set prices, chain fallbacks and call a model directly.

A model is an entry in `epigram.toml` with a name of your choice. This is the smallest one, a scripted model that needs no key:

```toml
[models.fast]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
```

A route uses it by name: `@chat(model="fast")`. The steps below add a second model that fails on purpose, so that you can watch a fallback without a provider account. They need a project from the `chat` template and an API key, see [Quickstart](../getting-started/quickstart.md).

## 1. Configure a model with a fallback

Add this to `epigram.toml`. Nothing listens on port 9, so every call to `main` fails, and epigram moves on to `fast`:

```toml
[providers.offline]
base_url = "http://127.0.0.1:9"
api_key_env = "OFFLINE_KEY"

[models.main]
provider = "offline"
name = "<model-id>"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
fallback = ["fast"]
```

## 2. Use the model in a route

```python
# app/routes/ask.py
from epigram import Chat, Context, chat, stream


@chat(model="main")   # main, then fast
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
```

The route does not mention the fallback. It belongs to the model.

## 3. Start the app

The key variable must have a value, or the call ends before the fallback:

```bash
export OFFLINE_KEY="placeholder"
epigram dev
```

## 4. Send a request

In a second terminal:

```bash
export APP_KEY="<your-key>"
curl http://127.0.0.1:3000/ask \
  -H "Authorization: Bearer $APP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "hi"}], "stream": false}'
```

```text
{"text":"Hello from mock","finish_reason":"stop","usage":{"tokens_in":1,"tokens_out":3,"tokens_cached":0,"estimated":false},"model":"fast","cost_usd":0.0,"request_id":"<request-id>"}
```

`model` is the model that answered: `fast`, not `main`.

## 5. See the fallback in the trace

```bash
epigram traces <request-id>
```

```text
epigram.model    error  model=main attempt=1 outcome=error key_source=env
epigram.model    ok     model=fast attempt=2 reason=upstream_error outcome=ok key_source=env
```

The trace has one `epigram.model` line per attempt. Only those two lines are shown here, without the timing.

A record can take a second to appear in the log.

## Configure a real model

Name a provider, the provider's own model ID and your prices:

```toml
[providers.openai]
api_key_env = "OPENAI_API_KEY"

[providers.anthropic]
api_key_env = "ANTHROPIC_API_KEY"

[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 0.15
price_out_per_mtok = 0.60
fallback = ["backup"]

[models.backup]
provider = "anthropic"
name = "<model-id>"
price_in_per_mtok = 0.25
price_out_per_mtok = 1.25
```

The prices are examples, in USD per million tokens. Set your own: epigram ships no price table because prices change too often. Wrong prices mean wrong budgets and cost reports.

Provider keys come only from the environment variables named by `api_key_env`, read at request time. Run `epigram doctor` to see whether each one is set. Every key of a model is in [epigram.toml](../api-reference/configuration.md#modelsname).

## Providers

An adapter turns each provider's stream into epigram's `Delta` events, so a route does not change with the provider.

| `provider` | What it is |
|---|---|
| `openai` | The OpenAI API |
| `anthropic` | The Anthropic API |
| `local` | A GGUF file on the embedded engine. See [Local Models](local-models.md) |
| `mock` | A scripted model for tests and the starter templates |
| `onnx`, `python` | Models that are not language models. See [Any Model](any-model.md) |
| the name of a `[providers.<name>]` table | An OpenAI-compatible server at `base_url`, or any AI API with `protocol = "http"` |

## Fallback chains

epigram tries each model in `fallback` in order when the one before it fails with a retryable error. A `local` model can be in the list. Chains are flattened and de-duplicated. An unknown name or a cycle is a config error.

| What fails | What happens |
|---|---|
| A timeout, HTTP 429 or 5xx, a dropped connection | The next model is tried |
| A missing key variable, a rejected request | The chain ends |
| Every model of the chain | `upstream_unavailable` (503), or `timeout` (504) when the failure was a timeout |
| A stream that already sent its first token | The stream ends with an SSE `error` event. epigram cannot switch models without repeating output |

> **Warning:** Each model of the chain gets one try per call. epigram does not call the same model again after a timeout, a 429 or a 5xx, so a model without a `fallback` fails the request at the first such error. Set a `fallback` on the model of every route that matters.

## Worst-case number of model calls

Three things can call a model again: the fallback chain, a schema route's `on_fail`, and a job's `retries`. They multiply, so count before you stack them.

`C` is the number of models in the route model's chain: the model plus its `fallback` list, followed through each fallback's own list. `C_m` is the same for model `m`.

| Setup | Most model calls for one request or job run |
|---|---|
| A route, one `ctx.model` call | `C` |
| `guard.output(schema=..., on_fail="block")` | `C` |
| `guard.output(schema=..., on_fail="retry:N")` | `C × (1 + N)` |
| `guard.output(schema=..., on_fail="fallback:m")` | `C + C_m` |
| `@job(..., retries=R)` | `(1 + R) ×` the calls of one run |

Example: `fast` falls back to `backup` (`C = 2`) and the route has `on_fail="retry:2"`: at most 6 calls. A chain fallback happens only on a retryable error before the first token, so most requests make one call.

How a schema retry or fallback works:

- It repeats the last model call of the handler, with its messages, system prompt and options. Without `max_tokens` in that call, the request's output cap applies.
- A retry always goes to the route's model, also when the last call went to another one.
- It has its own token estimate, budget reservation and cost.
- The input caps of `[policy]` are not applied again. They hold for what the client sent, not for what your handler added.

One deadline covers every call of a request. `[policy] request_timeout_s` counts from the start of the request, and schema retries and fallbacks run inside it, so they never extend it. The request ends with `request_timeout` (504). A job run has no request deadline: each model call is bounded by the provider's `timeout_s`.

Calls your own handler makes through `ctx.models` add to the counts above.

The trace shows why each extra call happened. An `epigram.model` span has the attribute `reason`: `upstream_error` (the previous model of the chain failed), `schema_retry` or `schema_fallback` (the route's `on_fail`). See [Observability](observability.md#traces).

> **Warning:** Do not write your own retry loop around `ctx.model` on a schema route. `on_fail` already retries, and a loop in the handler multiplies the counts above.

## Try a model in the console

`epigram console` starts your app and opens a Python prompt, so you can try one line without writing a route or a test. This is a session in a new project (`epigram new my-app`). `requests_per_min` in `epigram.toml` was changed from 60 to 5 before `reload()`, and `...` in the traceback replaces a line inside epigram:

```text
$ epigram console
Created the dev admin key: epigram-data/dev-key.txt
epigram 0.1.0 console: profile dev, data in epigram-data
  app       the running Epigram app
  config    settings from epigram.toml and the environment
  models    fast: await models["fast"].complete([Message(role="user", content="hi")])
  services  FakeTickets
  prompts   none
  client    HTTP client for this app: (await client.get("/healthz")).json()
  ctx       a request context, as a handler gets it
  reload()  load app/ and epigram.toml again; your variables stay
Ctrl-C stops a running call. Ctrl-D leaves.
epigram(dev)> r = await models["fast"].complete([Message(role="user", content="hi")])
epigram(dev)> r.text, r.usage.tokens_out, r.cost_usd
('Hello from mock', 3, 0.0)
epigram(dev)> (await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})).json()["text"]
'Hello from mock'
epigram(dev)> models["smart"]
Traceback (most recent call last):
  File "<console-4>", line 1, in <module>
    models["smart"]
    ~~~~~~^^^^^^^^^
  ...
KeyError: "no model 'smart'; models: fast"
epigram(dev)> reload()
Reloaded app/ and epigram.toml.
epigram(dev)> r.text, config.limits["default"].requests_per_min
('Hello from mock', 5)
epigram(dev)> import asyncio; await asyncio.sleep(60)
^CKeyboardInterrupt
```

Calls on `models` are real requests: they count against your limits and budgets, the default guards run, and `epigram logs tail` shows them with the route `console`. With a hosted model they cost money.

For scripts and coding agents, `-c` runs code and exits with a proper exit code:

```bash
epigram console -c '(await models["fast"].complete([Message(role="user", content="hi")])).text'
```

The console cannot run while `epigram dev` uses the same data directory. See [epigram console](../api-reference/cli.md#epigram-console) for the way around it, every name at the prompt, history and production.

## Call a model directly

```python
result = await ctx.model.complete(messages, max_tokens=512, temperature=0.2)

async for delta in ctx.models["backup"].stream(messages):
    print(delta.text)

vectors = await ctx.models["embedder"].embed(["a", "b"])   # list[list[float]]
```

| Name | Model | Options of the request |
|---|---|---|
| `ctx.model` | The route's model | The request's `max_tokens` and `temperature` are layered in |
| `ctx.models["name"]` | Any configured model | None |

Both apply the model's fallback chain. Both run inside the request pipeline, so their usage is accounted and a disconnect cancels them. See [Model](../api-reference/model.md).

## Canary

A canary is another full model entry that receives a share of your tenants, so you can try a new model on real traffic.

### 1. Add the new model and point the old one at it

```toml
[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 0.15
price_out_per_mtok = 0.60
fallback = ["backup"]
canary = "fast_next"
canary_weight = 0.1          # 10% of tenants
canary_seed = ""             # change it to pick other tenants

[models.fast_next]
provider = "openai"
name = "<new-model-id>"
price_in_per_mtok = 0.15
price_out_per_mtok = 0.60
fallback = ["backup"]
```

### 2. Compare the versions while traffic runs

```bash
epigram canary status
```

It shows requests, error rate, p50 and p95 latency, cost and mean feedback score per version. See [CLI](../api-reference/cli.md#epigram-canary-status). Compare quality offline with [evals](prompts-evals-feedback.md).

### 3. Promote or stop

epigram never rolls back by itself. Edit `epigram.toml`:

- To promote, point the model's `name` at the new model, or route to the canary entry and remove `canary`.
- To stop, set `canary_weight = 0`.

### Rules

The canary must follow these rules ([F116](../api-reference/diagnostics.md#f116)): it must be another configured model of the same kind and must not have a canary of its own, and `canary_weight` is from 0 to 1. With `canary_weight = 0` (the default) nothing changes.

### Who gets the canary

epigram hashes the tenant id (the key id for a key without a tenant), the model name and `canary_seed`. A tenant whose hash falls in the first `canary_weight` share always gets the canary, so one customer sees one version. The pick reads and writes no storage.

The weight counts tenants, not requests. One large tenant can carry much more than `canary_weight` of the traffic; `epigram canary status` shows the real share. Requests on `unsafe_public` routes have no tenant or key and always get the model itself.

### What the canary changes

- **Where it applies.** To the route's model (`ctx.model`) and to `ctx.models["fast"]`.
- **Fallback.** A request sent to the canary uses the canary's own `fallback` list, so give the canary one.
- **Records.** The request record and every `epigram.model` span carry `canary: true`, and `epigram_model_requests_total` has a `canary` label. `model` is the entry that served the request, so costs split per entry without anything extra (see [Observability](observability.md)).
- **Budget.** It holds the worst case of the chain that will serve the request: the canary's chain for a canary tenant.
- **Cache.** A shared `@cache` keeps the canary's answers apart from the model's.

## Cost accounting

After each call epigram records real token usage from the provider response. If the provider gives none, it falls back to an estimate (`estimated = True`). Cost is tokens times the prices of the model that served the request.

```bash
epigram costs --by key --since 7d
```

See [CLI](../api-reference/cli.md#epigram-costs).

### Prompt caches

Some providers keep the start of a prompt and charge less when the next request begins with the same text. epigram records what the provider reports:

| Tokens | Price key |
|---|---|
| Read from a cache (`tokens_cached`) | `price_cache_read_per_mtok` |
| Written to a cache | `price_cache_write_per_mtok` |

Both prices are optional. Without them, cached tokens cost the normal input price in your reports and budgets.

A cache matches from the start of the prompt. Keep the system text the same for every request, and put text that changes, such as retrieved documents, right before the last message.

> **Note:** epigram reads and prices these counts, but never asks Anthropic for prompt caching: its requests to Anthropic hold nothing that turns it on. Do not plan a budget around cached tokens there.

## Limits and gotchas

- Pre-call token estimates can differ from billed usage. A budget reservation uses such an estimate, so the real cost can differ a little from it.
- Every `ctx.model` and `ctx.models[name]` call has its own reservation and cost. `usage` and `cost_usd` in the response are their sum.
- Limits and budgets are per process. See [Security](security.md#rate-limits-and-budgets).
- `price_in_per_mtok` and `price_out_per_mtok` are required for every language model. Other models use a price per call or per unit (see [Any Model](any-model.md#pricing)). A missing price is a config error.
- Each fallback model has its own prices, so a fallback can change cost per request.
- Changing a model's `name` changes cache keys, so the [cache](caching.md) starts cold. Prices are not part of the key. A new price applies to later calls only.

## Related

- [Model](../api-reference/model.md)
- [epigram.toml](../api-reference/configuration.md)
- [Epigram](../api-reference/epigram-app.md)
- [Request Lifecycle](../architecture/request-lifecycle.md)
- [Overview](../architecture/overview.md)
