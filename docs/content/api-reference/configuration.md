# epigram.toml

`epigram.toml` holds all server, storage, provider, model and limit settings, with profile overrides; secrets are read from environment variables only.

## Sections

All sections are optional. A key without a value in the file has the default shown on this page.

| Section | Use it for |
|---|---|
| [`edition`](#edition) | Pinning epigram's defaults for this project |
| [`[server]`](#server) | Address, port, shutdown, body size |
| [`[storage]`](#storage) | Data folder and what the logs keep |
| [`[providers.<name>]`](#providersname) | Where hosted models are, and which variable holds the key |
| [`[models.<name>]`](#modelsname) | Every model, its settings and its prices |
| [`[limits.<profile>]`](#limitsprofile) | Rate limits and budgets of an API key |
| [`[policy]`](#policy) | Timeout and input caps of every route |
| [`[pii]`](#pii) | Which kinds of personal data are detected |
| [`[guard]`](#guard) | Defaults of the input and output guards |
| [`[guard.classifier]`](#guardclassifier) | The safety model behind `moderation` |
| [`[eval]`](#eval) | Defaults of `epigram eval` |
| [`[observe]`](#observe) | Spans per request, and trace export in `[observe.otlp]` |
| [`[byok]`](#byok) | Master keys for provider keys of tenants |
| [`[cache]`](#cache) | Size and lifetime of the response cache |
| [`[jobs]`](#jobs) | Workers and cleanup of background jobs |
| [`[webhooks.<name>]`](#webhooksname) | Where job notifications are sent |
| [`[deploy]`](#deploy) | The server that `epigram deploy` uses |
| [`[adapters]`](#adapters) | Which adapter implements a port |
| [`[check]`](#check) | Project rules of `epigram check` |
| [`[app]`](#app) | Your own settings |
| [`[profile.<name>]`](#profilename) | Overrides for one profile |

## Example

```toml
#:schema ./.epigram/schema/epigram.toml.json
edition = "2026"

[server]
host = "127.0.0.1"          # Docker image sets 0.0.0.0
port = 8000
drain_seconds = 30
max_body_bytes = 1048576

[storage]
path = "./epigram-data"
log_retention_days = 30
log_prompts = "redacted"

[providers.openai]
api_key_env = "OPENAI_API_KEY"
base_url = "https://api.openai.com/v1"   # any OpenAI-compatible server

[providers.anthropic]
api_key_env = "ANTHROPIC_API_KEY"

[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 0.15     # required; 0 for free models
price_out_per_mtok = 0.60
chars_per_token = 4.0
fallback = ["local"]

[models.local]
provider = "local"
path = "models/<file>.gguf"
n_ctx = 4096
max_seqs = 16
gpu_layers = "auto"
threads = "auto"
prefix_cache = true
shared_prefix = false
price_in_per_mtok = 0
price_out_per_mtok = 0

[limits.default]
requests_per_min = 60
tokens_per_min = 40000
budget_usd_per_day = 5.0
budget_usd_per_month = 100.0

[policy]
request_timeout_s = 120
max_input_tokens = 8000
max_messages = 100
max_output_tokens = 4096

[profile.dev.server]
port = 3000
```

Prices are your own numbers. Replace `<model-id>` and `<file>` with your own values too.

## Profiles and environment override

A value can come from three places. The last one that sets it wins:

1. The base settings in `epigram.toml`.
2. The `[profile.<name>]` tables of the active profile.
3. An environment variable `EPIGRAM__<SECTION>__<KEY>`, with double underscores as separators.

```bash
EPIGRAM__SERVER__PORT=9000 epigram run --profile staging
```

**Choosing a profile.** Use `--profile` or `EPIGRAM_PROFILE`. The default is `dev` for `epigram dev` and `prod` for `epigram run`.

**What a variable can set.** Any key inside a section. `edition` is outside all sections, so it has no variable. How values are read is in [Configuration and Profiles](../guides/configuration.md#environment-overrides).

**Errors.** An unknown section or key is an error; only `[app]` is free-form. All problems are reported together in one `ConfigError`, with a [diagnostic code](diagnostics.md) where one applies:

| Code | Problem |
|---|---|
| [F101](diagnostics.md#f101) | Unknown key |
| [F102](diagnostics.md#f102) | Wrong type or value |
| [F103](diagnostics.md#f103) | Missing key |
| [F104](diagnostics.md#f104) | Unknown fallback model |
| [F105](diagnostics.md#f105) | Unknown provider |

> **Warning:** Never put secrets in `epigram.toml`. Provider keys go in environment variables, and the file only names the variable. epigram does not log provider keys and redacts them from errors.

## edition

Pins epigram's defaults for this project. A later epigram version can then change a default without changing your app, until you move to the new edition.

```toml
edition = "2026"
```

This is a top-level key: put it before any table. `"2026"` is the only edition today.

- **Missing.** epigram uses the newest edition and logs warning [F110](diagnostics.md#f110). `epigram dev` and `epigram run` show it; one-shot commands do not.
- **Unknown**, for example `"1999"`. Error [F111](diagnostics.md#f111), exit code 2.

## JSON Schema

The schema lets an editor complete keys and flag unknown ones as you type. `epigram new` writes it to `.epigram/schema/epigram.toml.json`, and the first line of the generated `epigram.toml` points to it:

```toml
#:schema ./.epigram/schema/epigram.toml.json
```

- **Editors.** You need a TOML language server that reads `#:schema`, for example Taplo, which the Even Better TOML extension uses.
- **Always current.** [`epigram schema config`](cli.md#epigram-schema) prints the schema from epigram's own config models, so it matches the installed version.
- **Shape only.** Cross checks, such as unknown providers or fallback models, run when epigram loads the file. Tables under `[profile.<name>]` are accepted as free-form objects.

> **Note:** The templates' `.gitignore` ignores `.epigram/`, so a fresh clone has no schema file. Recreate it with `epigram schema config --out .epigram/schema/epigram.toml.json`.

## [server]

Where the server listens, and how it stops.

```toml
[server]
host = "127.0.0.1"
port = 8000
```

| Key | Type | Default | Description |
|---|---|---|---|
| `host` | `str` | `"127.0.0.1"` | Address to bind. The Docker image sets `0.0.0.0`. |
| `port` | `int` | `8000` | Port to listen on. |
| `drain_seconds` | `float` | `30` | How long shutdown waits for open streams and running jobs. |
| `max_body_bytes` | `int` | `1048576` | Largest accepted request body, checked before parsing. |

The CLI flags `--host` and `--port` override the file.

## [storage]

Where epigram keeps its data, and what the event log holds.

```toml
[storage]
path = "./epigram-data"
log_prompts = "redacted"
```

| Key | Type | Default | Description |
|---|---|---|---|
| `path` | `str` | `"./epigram-data"` | Folder for SQLite and the event log. See [Storage and Data](../architecture/storage-and-data.md). |
| `log_retention_days` | `int` | `30` | Event log segments older than this are deleted, and [agent runs](../guides/tools-and-agents.md#what-is-recorded) that finished longer ago. |
| `log_prompts` | `"off"`, `"redacted"` or `"full"` | `"redacted"` | Prompt and output text in the log. `"redacted"` stores the text with personal data replaced by typed placeholders. It also applies to the text of an [agent run](../guides/tools-and-agents.md#what-is-recorded) once the run ends. |
| `log_media` | `"off"` or `"meta"` | `"meta"` | Media in logs. `"meta"` keeps media type, size and SHA-256, never bytes. |

See [Log privacy](../guides/observability.md#log-privacy).

## [providers.<name>]

One table per provider: where it is, and which environment variable holds its key.

```toml
[providers.openai]
api_key_env = "OPENAI_API_KEY"

[providers.my_server]              # any OpenAI-compatible server
base_url = "https://<api-host>/v1"
api_key_env = "MY_SERVER_KEY"
```

| Key | Type | Default | Description |
|---|---|---|---|
| `api_key_env` | `str` | none | Name of the environment variable that holds the provider key. Read at request time. If the variable is empty, the request fails with an upstream error that is not retried on a fallback. |
| `base_url` | `str` | provider default | Endpoint. `openai` defaults to the OpenAI endpoint. Any name of your own needs a `base_url`. |
| `timeout_s` | `float` | `60` | Upstream request timeout. A timeout moves on to the next fallback model, and is `timeout` (504) when none is left. |
| `protocol` | `"openai"` or `"http"` | `"openai"` | `"openai"` is an OpenAI-compatible server. `"http"` is any other hosted AI API, see [HTTP API models](#http-api-models). |
| `auth` | `str` | `"bearer"` | How the key is sent, for `protocol = "http"` only: `"bearer"` or `"header:<Name>"`. |
| `structured_output` | `bool` | `false` | The provider supports strict JSON-schema output. Set it only for a server you know does: "OpenAI-compatible" servers differ. |

**Built-in names.** `openai`, `anthropic`, `local`, `mock`, `onnx` and `python` need no table, except to set a key variable or a URL. Any other `[providers.<name>]` is an OpenAI-compatible server, unless it sets `protocol = "http"`.

**Structured output.** With `structured_output = true`, schema routes ask the provider to enforce the schema: `response_format` (`json_schema`) on OpenAI-compatible servers, `output_config.format` on Anthropic. See [Schema output](../guides/guardrails.md#schema-output).

## [models.<name>]

One table per model. Routes refer to the name, for example `model="fast"`.

Which keys a model takes depends on its provider:

| Kind | `provider` | Priced per |
|---|---|---|
| [Hosted language model](#hosted-models) | `openai`, `anthropic`, or your own OpenAI-compatible `[providers.<name>]` | Token |
| [Local language model](#local-models) | `local` | Token |
| [ONNX model](#onnx-models) | `onnx` | Call or unit |
| [Python model](#python-models) | `python` | Call or unit |
| [HTTP API model](#http-api-models) | Your own `[providers.<name>]` with `protocol = "http"` | Call or unit |
| Scripted model, no network and no file | `mock` | Token |

The templates and tests use `mock`. A `provider` that is none of these is [F105](diagnostics.md#f105).

**Keys of every model.** [Canary](#canary) keys fit every model too.

| Key | Type | Default | Description |
|---|---|---|---|
| `provider` | `str` | required | A built-in provider name, or the name of a `[providers.<name>]` table. |
| `fallback` | list of `str` | `[]` | Other models to try, in order, when this one fails. An unknown name ([F104](diagnostics.md#f104)) or a cycle is a config error. |

**Keys of every language model**, hosted, local and mock. They also need the [token prices](#prices).

| Key | Type | Default | Description |
|---|---|---|---|
| `max_tokens` | `int` | `1024` | Output cap when neither the call, the request nor the route sets one. |
| `chars_per_token` | `float` | `4.0` | Used to estimate tokens before a call. At least `0.1`. A loaded local model counts its tokens exactly instead. |

### Hosted models

A language model behind OpenAI, Anthropic or any OpenAI-compatible server. See [Models and Fallback](../guides/models-and-fallback.md).

```toml
[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 0.15
price_out_per_mtok = 0.60
fallback = ["backup"]          # another [models.<name>]
```

| Key | Type | Default | Description |
|---|---|---|---|
| `name` | `str` | required | The provider's model ID. |
| `key_source` | `"env"`, `"tenant"` or `"tenant_or_env"` | `"env"` | Where the provider key comes from: your app's variable, the tenant's stored key, or the tenant's key when there is one. |

**Rules for `key_source`.** [Tenant Keys (BYOK)](../guides/byok.md) explains the setup.

- Tenant keys need `epigram[byok]` ([F113](diagnostics.md#f113)) and the master key variable ([F108](diagnostics.md#f108)).
- A fallback chain that mixes sources is [F109](diagnostics.md#f109).
- `local`, `mock`, `onnx` and `python` models have no provider key, so the key is [F107](diagnostics.md#f107) there.

### Local models

A GGUF language model on the embedded engine. See [Local Models](../guides/local-models.md).

```toml
[models.local]
provider = "local"
path = "models/<file>.gguf"
n_ctx = 4096
max_seqs = 16
price_in_per_mtok = 0
price_out_per_mtok = 0
```

| Key | Type | Default | Description |
|---|---|---|---|
| `path` | `str` | required | The GGUF file. A relative path starts at the project root. |
| `n_ctx` | `int` | `4096` | Context window in tokens: one KV pool that all sequences share. |
| `max_seqs` | `int` | `16` | Most sequences at the same time, 1 to 256. At most 248 with `prefix_cache` on, unless the model is for embeddings. Outside the range is [F102](diagnostics.md#f102). |
| `gpu_layers` | `int` or `"auto"` | `"auto"` | Layers on the GPU. `"auto"` offloads all layers on Metal or CUDA when available. |
| `threads` | `int` or `"auto"` | `"auto"` | CPU threads. |
| `prefix_cache` | `bool` | `true` | Reuse cached prompt prefixes. See [Prefix cache](../architecture/inference-engine.md#prefix-cache). |
| `shared_prefix` | `bool` | `false` | Share cached prefixes across tenants. |
| `embedding` | `bool` | `false` | Load the model for embeddings and serve `@embed` routes. |

**Prefix cache size.** The engine keeps up to 32 prompts per model, and fewer when `max_seqs` is above 224. The cache needs at least 8 of the 256 sequences, which is why `max_seqs` stops at 248 with the cache on.

### ONNX models

A model file that runs in the server process, for [`@predict`](decorators.md#predict) routes. See [ONNX models](../guides/any-model.md#onnx-models).

```toml
[models.clf]
provider = "onnx"
path = "models/classifier.onnx"
price_per_call = 0
```

| Key | Type | Default | Description |
|---|---|---|---|
| `path` | `str` | required | The `.onnx` file. A relative path starts at the project root. |
| `threads` | `int` or `"auto"` | `"auto"` | CPU threads. |
| `max_batch` | `int` | `32` | Largest micro-batch. At least 1. |
| `max_wait_ms` | `float` | `2.0` | How long a batch waits to fill, in milliseconds. At least 0. |
| `onnx_library` | `str` | `""` | Path to the ONNX Runtime shared library. Empty: the one from `epigram[onnx]`. |

ONNX models need `epigram[onnx]` or `onnx_library` ([F113](diagnostics.md#f113)).

### Python models

A class of your own, for `@predict` routes. See [Python models](../guides/any-model.md#python-models).

```toml
[models.churn]
provider = "python"
entry = "app.ml.churn:ChurnModel"
price_per_call = 0
```

| Key | Type | Default | Description |
|---|---|---|---|
| `entry` | `str` | required | The class, as `"module.path:ClassName"`. |
| `pool` | `"process"` or `"thread"` | `"process"` | Kind of worker. |
| `workers` | `int` | `1` | Number of workers. At least 1. |
| `max_batch` | `int` | `32` | Largest micro-batch. At least 1. |
| `max_wait_ms` | `float` | `2.0` | How long a batch waits to fill, in milliseconds. At least 0. |

### HTTP API models

Any other hosted AI API, such as OCR or speech, for `@predict` routes. The provider sets `protocol = "http"`. See [Hosted AI APIs](../guides/any-model.md#hosted-ai-apis).

```toml
[providers.vision]
protocol = "http"
base_url = "https://<api-host>/v1"
api_key_env = "VISION_KEY"

[models.ocr]
provider = "vision"
endpoint = "/ocr"
price_per_unit = 0.01
unit = "image"
units_field = "usage.images"
```

| Key | Type | Default | Description |
|---|---|---|---|
| `endpoint` | `str` | required | Path of the model's endpoint, added to the provider's `base_url`. |
| `request` | `"json"` or `"raw"` | `"json"` | How the input is sent: a dict as JSON, or a `File` as the raw body. |
| `units_field` | `str` | none | Dotted path in the response JSON that holds the unit count. Without it, one call is one unit. |
| `key_source` | `"env"`, `"tenant"` or `"tenant_or_env"` | `"env"` | As for [hosted models](#hosted-models). |

### Prices

Prices are in USD, and you set them yourself. epigram ships no price table, because prices change too often. A missing price is a config error; use `0` for free models.

**Language models** are priced per token. Both main prices are required ([F103](diagnostics.md#f103)).

| Key | Type | Default | Description |
|---|---|---|---|
| `price_in_per_mtok` | `float` | required | USD per million input tokens. |
| `price_out_per_mtok` | `float` | required | USD per million output tokens. |
| `price_cache_read_per_mtok` | `float` | the input price | USD per million input tokens read from the provider's prompt cache (`usage.tokens_cached`). At least 0. |
| `price_cache_write_per_mtok` | `float` | the input price | USD per million input tokens written to the provider's prompt cache (`usage.tokens_cache_write`). At least 0. |

**All other models** (ONNX, Python, HTTP API) take exactly one form: `price_per_call`, or `price_per_unit` with `unit`. Any other mix is [F112](diagnostics.md#f112).

| Key | Type | Default | Description |
|---|---|---|---|
| `price_per_call` | `float` | none | USD per call. |
| `price_per_unit` | `float` | none | USD per unit. Needs `unit`. |
| `unit` | `str` | none | Label for the unit, such as `"image"`, `"audio_second"` or `"character"`. |
| `max_units_per_call` | `float` | `1.0` | Most units one call can bill, with `price_per_unit` only. The budget reserves `price_per_unit` times this before each call. |

Set `max_units_per_call` to a real maximum, for example the page limit of a document API. The units are known only after a call, so if calls bill more than this, several at once can run past the budget.

### Canary

Sends a share of tenants to another model entry, to roll out a new version. Works on any model. See [Canary](../guides/models-and-fallback.md#canary) for how tenants are picked.

```toml
[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 0.15
price_out_per_mtok = 0.60
canary = "fast_next"           # another [models.<name>]
canary_weight = 0.1
```

| Key | Type | Default | Description |
|---|---|---|---|
| `canary` | `str` | `""` | Name of the model entry that receives a share of tenants. Empty: no canary. |
| `canary_weight` | `float` | `0.0` | Share of tenants sent to the canary, from 0 to 1. |
| `canary_seed` | `str` | `""` | Change it to pick other tenants. |

The canary must exist, be a different model of the same kind, and have no canary of its own. Anything else, or a weight outside 0 to 1, is [F116](diagnostics.md#f116).

## [limits.<profile>]

Rate limits and budgets. An API key is issued with one of these profiles, for example `epigram keys create --tenant acme --limits default`.

```toml
[limits.default]
requests_per_min = 60
budget_usd_per_day = 5.0
```

| Key | Type | Default | Description |
|---|---|---|---|
| `requests_per_min` | `int` | `60` | Requests per minute and key, refilled continuously. Charged once per request on AI and plain routes. |
| `tokens_per_min` | `int` | `40000` | Tokens per minute and key. Every call of a language model is charged with an estimate, then corrected with real usage. |
| `budget_usd_per_day` | `float` | `5.0` | Daily spend cap. A call that could pass the cap is refused before it runs. |
| `budget_usd_per_month` | `float` | `100.0` | Monthly spend cap. |

- **Budgets reserve first.** Every model call reserves its worst-case cost before it runs. The input is an estimate, so the real cost can differ a little. See [Rate limits and budgets](../guides/security.md#rate-limits-and-budgets).
- **Limits are per process.** With several replicas they multiply. There is no shared store yet.

## [policy]

Limits that every route gets, on top of auth, rate limits, budgets and `max_body_bytes`. A route opts out only with an explicit `unsafe_*` option, see [Policy opt-outs](decorators.md#policy-opt-outs).

```toml
[policy]
request_timeout_s = 120
max_input_tokens = 8000
```

| Key | Type | Default | Description |
|---|---|---|---|
| `request_timeout_s` | `float` | `120` | Time limit for the whole request, including auth, reading the body and streaming. Over it, the client gets `request_timeout` (504). |
| `max_input_tokens` | `int` | `8000` | Input size limit, estimated with the model's `chars_per_token`. Over it, the client gets `input_too_large` (413). |
| `max_messages` | `int` | `100` | Messages per request; on `@embed`, input strings. Over it, the client gets `input_too_large` (413). |
| `max_output_tokens` | `int` | `4096` | Caps `max_tokens` from the request, the decorator and the model. Larger values are lowered, not rejected. |

**Timeout during a stream.** The stream ends with an `error` event, and the model call is cancelled.

**Order on an AI route:**

1. Auth
2. Body size
3. Input caps. A request they reject uses no rate limit token.
4. Rate limits
5. [Input guards](../guides/guardrails.md)
6. The cache lookup of a `@cache` route
7. The safety model, when it can block
8. Budgets
9. The model call

**Order on a plain route:** auth, body size, then the request rate limit.

**Every `ctx.models[name]` call**, on any route, gets the input caps, the output cap, the token rate limit and the budget reservation before the model is called. The timeout covers all of it. See [Policy pack](../guides/security.md#policy-pack).

## [pii]

Which detectors the scanner for personal data runs. The guards use them too, unless `[guard]` names others.

```toml
[pii]
detectors = ["email", "phone", "card", "secret"]
```

| Key | Type | Default | Description |
|---|---|---|---|
| `detectors` | list of detector names | all seven | Any of `"email"`, `"phone"`, `"card"`, `"nik"`, `"npwp"`, `"iban"` and `"secret"`. Another name is [F115](diagnostics.md#f115). |

What each one finds is in [PII detectors](guard-and-cache.md#pii-detectors). Detection is always strict: there is no key to make it looser.

## [guard]

Defaults for the guards of every `@chat`, `@generate` and `@predict` route. An option on a [guard decorator](guard-and-cache.md) overrides its default for one route. See [Guardrails](../guides/guardrails.md).

```toml
[guard]
injection = "block"
untrusted = "drop"
link_hosts = ["docs.example.com", "*.cdn.example.com"]
```

A value that is not allowed is [F115](diagnostics.md#f115). Settings that weaken a safe default are allowed, but reported as [F806](diagnostics.md#f806).

**For all checks**

| Key | Type | Default | Description |
|---|---|---|---|
| `mode` | `"enforce"` or `"observe"` | `"enforce"` | `"observe"` records what a guard would block and blocks nothing. Masking and stripping still happen. Outside the `dev` profile it is [F808](diagnostics.md#f808). |
| `log_flagged_text` | `bool` | `false` | Keep the text of requests that a guard blocked or would have blocked. `[storage] log_prompts` still applies. |

**Personal data and keys**

| Key | Type | Default | Description |
|---|---|---|---|
| `input_pii` | `"mask"`, `"block"` or `"allow"` | `"allow"` | What happens to personal data in a request. |
| `input_detectors` | list of detector names | `[]` | Detectors for input. Empty: the `[pii]` detectors. |
| `output_pii` | `"mask"`, `"block"` or `"allow"` | `"mask"` | What happens to personal data in model output. `"allow"` is [F806](diagnostics.md#f806). |
| `output_detectors` | list of detector names | `["secret"]` | Detectors for output. Masking or blocking without `"secret"` is [F806](diagnostics.md#f806). |
| `max_holdback_bytes` | `int` | `512` | Most bytes the scanner holds back in a stream while a match is still open, from 64 to 4096. A match still open at the cap is masked as its kind. |

**Input and untrusted text**

| Key | Type | Default | Description |
|---|---|---|---|
| `hidden_text` | `"strip"` or `"allow"` | `"strip"` | Remove hidden characters from the input and from `ctx.untrusted` texts. `"allow"` is [F806](diagnostics.md#f806). |
| `injection` | `"off"`, `"observe"` or `"block"` | `"observe"` | Known injection wording in the input. |
| `untrusted` | `"off"`, `"observe"`, `"drop"` or `"block"` | `"observe"` | What happens to a [`ctx.untrusted`](context.md#ctxuntrusted) text with a hit. |
| `blocklist_max_phrases` | `int` | `10000` | Most phrases in one blocklist. At least 1. |

**Links and images in answers**

| Key | Type | Default | Description |
|---|---|---|---|
| `images` | `"allow"`, `"observe"`, `"strip"` or `"block"` | `"strip"` | Images from hosts that are not in `link_hosts`, and [style sheets](../guides/guardrails.md#style-sheets-in-an-answer). `"allow"` is [F806](diagnostics.md#f806). |
| `links` | `"allow"`, `"observe"`, `"strip"` or `"block"` | `"observe"` | Links to hosts that are not in `link_hosts`. |
| `link_hosts` | list of `str` | `[]` | Allowed hosts. `"docs.example.com"` is that host only, `"*.example.com"` is every host below it. No scheme, port, path or IP address. |

**Safety model**

| Key | Type | Default | Description |
|---|---|---|---|
| `moderation` | `"off"`, `"observe"`, `"block"`, or a table of category to one of them | `"off"` | The safety model, on both sides. In a table, a category that is not listed is off. Needs [`[guard.classifier]`](#guardclassifier), else [F410](diagnostics.md#f410). |

The prompt leak check has no key here: set `leak` on [`guard.output`](guard-and-cache.md#guardoutput).

### [guard.classifier]

The model behind `moderation`. How to choose and size it is in [Safety model](../guides/guardrails.md#safety-model).

```toml
[models.safety]
provider = "local"
path = "models/qwen3guard.gguf"
n_ctx = 8192
max_seqs = 8
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0

[guard.classifier]
model = "safety"
format = "qwen3guard"

[guard.moderation]
violence = "observe"
self_harm = "observe"
```

| Key | Type | Default | Description |
|---|---|---|---|
| `model` | `str` | required | A model from `[models.<name>]`. If it, a fallback or a canary of it is hosted, you get [F805](diagnostics.md#f805), because text leaves the process. |
| `format` | `"qwen3guard"`, `"openai_moderation"` or `"scores"` | required | How to ask the model and read its reply. See the table below. |
| `timeout_ms` | `int` | `2000` | Time limit for one whole check, from 1 to 60000. Outside the range is [F115](diagnostics.md#f115). |
| `on_error` | `"block"` or `"allow"` | `"block"` | When a check with `block` fails or is too slow: answer `guard_unavailable` (503), or let the text pass unchecked. `"allow"` is [F807](diagnostics.md#f807). |
| `strict` | `bool` | `false` | Count the verdict "Controversial" as a hit too. `qwen3guard` only. |
| `thresholds` | table of category to number | `{}` | Score from which a category is a hit: above 0, up to 1. Not with `qwen3guard`. |

| Format | Needs | Without `thresholds` |
|---|---|---|
| `qwen3guard` | `provider = "local"` | Gives labels, not scores |
| `openai_moderation` | A provider with `protocol = "http"` | Uses the flags in the reply |
| `scores` | An ONNX, Python or HTTP model | A score of 0.5 is a hit |

Any other mistake in this section is [F118](diagnostics.md#f118).

## [eval]

Defaults for [`epigram eval`](cli.md#epigram-eval).

```toml
[eval]
margin = 0.02
max_cost_usd = 1.0
```

| Key | Type | Default | Description |
|---|---|---|---|
| `margin` | `float` | `0.02` | How far below the baseline a candidate may score before the gate fails ([F604](diagnostics.md#f604)). From 0 to 1. |
| `max_cost_usd` | `float` | `1.0` | An eval run stops at this spend ([F605](diagnostics.md#f605)). At least 0. |
| `results_dir` | `str` | `".epigram/evals"` | Where results are written, relative to the project root. |

## [observe]

How much of a trace is stored. See [Traces](../guides/observability.md#traces).

| Key | Type | Default | Description |
|---|---|---|---|
| `max_spans` | `int` | `256` | Spans stored per request. Extra spans are counted, not stored. At least 1. |

### [observe.otlp]

Sends traces to an OpenTelemetry collector. It is off until you set `endpoint`.

```toml
[observe.otlp]
endpoint = "https://<collector-host>"
headers_env = "OTLP_HEADERS"
sample_ratio = 0.1
```

| Key | Type | Default | Description |
|---|---|---|---|
| `endpoint` | `str` | `""` | OTLP/HTTP endpoint. epigram adds `/v1/traces` when the address does not end with it. Empty: no export. |
| `headers_env` | `str` | `""` | Name of an environment variable that holds headers as `"k=v,k2=v2"`. |
| `sample_ratio` | `float` | `1.0` | Share of traces exported, from 0 to 1. |
| `include_text` | `bool` | `false` | Send prompt and output text. `true` is [F805](diagnostics.md#f805). |

Exported traces include [token counts and cost](../guides/observability.md#tokens-and-cost-in-exported-traces).

## [byok]

Where epigram finds the master keys that encrypt provider keys of tenants. Used when a model sets [`key_source`](#hosted-models). See [Tenant Keys (BYOK)](../guides/byok.md).

```toml
[byok]
master_key_env = "EPIGRAM_MASTER_KEY"
```

| Key | Type | Default | Description |
|---|---|---|---|
| `master_key_env` | `str` | `"EPIGRAM_MASTER_KEY"` | Environment variable with the base64 32-byte master key. |
| `previous_keys_env` | `str` | `"EPIGRAM_MASTER_KEY_PREVIOUS"` | Environment variable with older master keys, separated by commas. They only decrypt. |
| `cache_ttl_s` | `float` | `60` | Seconds a decrypted key stays in memory per process. At least 0. |

## [cache]

The store behind [`@cache`](decorators.md#cache). See [Caching](../guides/caching.md).

```toml
[cache]
max_bytes = 268435456
default_ttl = "1h"
```

| Key | Type | Default | Description |
|---|---|---|---|
| `max_bytes` | `int` | `268435456` | Size cap of the store. Above it, the least recently used entries are evicted. At least 1. |
| `default_ttl` | `str` | `"1h"` | Lifetime of an entry when `@cache` has no `ttl`: a number and `s`, `m`, `h` or `d`. |

> **Planned:** Keys for the semantic cache come with it (M6b).

## [jobs]

How background jobs run. See [Jobs and Batch](../guides/jobs-and-batch.md).

```toml
[jobs]
workers = 4
```

| Key | Type | Default | Description |
|---|---|---|---|
| `workers` | `int` | `2` | Most job runs at the same time, across all jobs. At least 1. |
| `lease_s` | `float` | `60` | Lease on a running job in seconds, renewed while it runs. When it runs out because the process died, the job is taken again. Greater than 0. |
| `keep_finished_days` | `int` | `7` | How long finished jobs and webhook deliveries are kept before they are pruned. At least 0. |

## [webhooks.<name>]

Where epigram sends a notification when a job is done. A job picks one by name at submit, with `?webhook=<name>`; clients never supply a URL.

```toml
[webhooks.done]
url = "https://<your-host>/hooks/epigram"
secret_env = "DONE_WEBHOOK_SECRET"
```

| Key | Type | Default | Description |
|---|---|---|---|
| `url` | `str` | required | Where deliveries are sent. An absolute `https://` URL without `user:password@`. `http://` works only in the `dev` profile. |
| `secret_env` | `str` | required | Name of the environment variable with the signing secret, never the secret itself. If the variable is empty, the server refuses to start ([F114](diagnostics.md#f114)). |

Deliveries are signed with the `Epigram-Signature` header. See [Webhooks](../guides/jobs-and-batch.md#webhooks).

## [deploy]

The server that [`epigram deploy`](cli.md#epigram-deploy) puts the app on. Settings only: secrets go through `epigram deploy env`.

```toml
[deploy]
server = "deploy@<your-server>"
port = 8000
health_timeout_s = 60
```

| Key | Type | Default | Description |
|---|---|---|---|
| `server` | `str` | `""` | `user@host`, or a `Host` from your ssh config, which is the place for an SSH port or key. Required to deploy. |
| `name` | `str` | `""` | Names the containers and the folder on the server: at most 40 lowercase letters, digits and dashes. Empty: made from the project folder's name. Give two apps on one server different names. |
| `port` | `int` | `8000` | Port on the server. Inside the container the app keeps `[server] port`. |
| `bind` | `str` | `"127.0.0.1"` | IP address of the server that the port listens on. The default is reachable from the server only, for a TLS proxy. |
| `data_dir` | `str` | `""` | Folder on the server for data, models and secrets: absolute, or starting with `~/`. Empty: `~/epigram/<name>`. Letters, digits, `.`, `_` and `-` only. |
| `platform` | `""`, `"linux/amd64"` or `"linux/arm64"` | `""` | Platform of the image. Empty: what the server's Docker reports. A value that differs from the server is refused. |
| `health_timeout_s` | `int` | `60` | Seconds a new version may take to become ready, 1 to 3600. Raise it for large local models. |

A value outside these rules is [F102](diagnostics.md#f102). To keep the server out of the file, set `EPIGRAM__DEPLOY__SERVER`.

## [adapters]

Which adapter implements each port of a [hexagonal layout](../guides/architecture-hexagonal.md). Each line is `<port> = "<impl>"`.

```toml
[adapters]
payments = "fake"

[profile.prod.adapters]
payments = "stripe"
```

- **The port** is the `typing.Protocol` in `app/ports/<port>.py`.
- **The adapter** is the `@service` class in `app/adapters/<port>/<impl>.py`.
- **Names** are module names: lowercase letters, digits and `_`, starting with a letter. Anything else is [F102](diagnostics.md#f102).

`epigram generate port <name>` adds the entry for its fake adapter.

**Errors.** [F301](diagnostics.md#f301), at startup and in `epigram check`, means one of these:

- A handler or service needs a port that has no entry here.
- The file of an entry does not exist.
- The adapter file does not have exactly one `@service` class.

## [check]

Settings for the project rules of [`epigram check`](cli.md#epigram-check).

```toml
[check]
disable = ["F503"]
severity = { F504 = "warning" }

[[check.forbid_import]]
module = "boto3"
in = "app/routes"
message = "call storage through app/services/storage.py"
```

| Key | Type | Default | Description |
|---|---|---|---|
| `disable` | list of codes | `[]` | Diagnostic codes `epigram check` does not report. |
| `severity` | table of code to `"error"`, `"warning"` or `"info"` | `{}` | Changes the severity of a code. Only `error` fails the check. |
| `eval` | `bool` | `false` | `epigram check --full` also runs the eval suites, on the mock model only. See [epigram check](../guides/epigram-check.md#run-eval-suites-in-the-check). |
| `forbid_import` | list of tables | `[]` | Imports your team does not allow, below. |

Each `[[check.forbid_import]]` table needs all three keys. A match is [F510](diagnostics.md#f510).

| Key | Type | Default | Description |
|---|---|---|---|
| `module` | `str` | required | A module name. Its submodules match too. |
| `in` | `str` | required | Project-relative path, such as `app/routes`. Files at or below it are checked. |
| `message` | `str` | required | Printed as the message of the diagnostic. |

**Turned-off rules stay visible.** `epigram check` reports every entry in `disable` and `severity` as warning [F802](diagnostics.md#f802). F802 itself and [F601](diagnostics.md#f601), a failing test, cannot be disabled or changed: such an entry has no effect. A code that epigram does not know is error [F101](diagnostics.md#f101) with a "did you mean" hint.

## [app]

Your own settings. The table is free-form, so epigram does not check its keys. Read a value as `config.app["key"]`, see [Read configuration in code](../guides/configuration.md#read-configuration-in-code).

```toml
[app]
kb_url = "https://<your-host>/kb"
```

## [profile.<name>]

Overrides any section above while that profile is active. Put the section name after the profile name.

```toml
[profile.dev.server]
port = 3000

[profile.prod.check]
eval = true
```

## Related

- [Configuration and Profiles](../guides/configuration.md)
- [Security](../guides/security.md)
- [CLI](cli.md)
