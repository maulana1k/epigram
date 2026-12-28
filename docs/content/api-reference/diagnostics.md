# Diagnostics

Every problem epigram reports about a project carries a stable code such as `F101`, with a severity, a message and often a hint.

## Find a code

Each code links to what it means, why you see it and how to fix it. [`epigram check`](cli.md#epigram-check) reports many of them; the entry says when another command or the server does.

**[Config (F1xx)](#config-f1xx)**

| Code | Severity | What it means |
|---|---|---|
| [F101](#f101) | error | Unknown config key |
| [F102](#f102) | error | Config value has the wrong type |
| [F103](#f103) | error | Required config key missing |
| [F104](#f104) | error | Unknown model in fallback |
| [F105](#f105) | error | Unknown provider |
| [F106](#f106) | warning | Provider key environment variable not set |
| [F107](#f107) | error | `key_source` set on a model without a provider key |
| [F108](#f108) | warning | Tenant keys used but the master key variable is not set |
| [F109](#f109) | warning | Fallback chain mixes key sources |
| [F110](#f110) | warning | Edition missing in epigram.toml |
| [F111](#f111) | error | Unknown edition |
| [F112](#f112) | error | Pricing does not match the model kind |
| [F113](#f113) | error | Optional component not installed or incompatible |
| [F114](#f114) | warning | Webhook misconfigured: secret environment variable not set or URL invalid |
| [F115](#f115) | error | Invalid `[guard]` or `[pii]` value |
| [F116](#f116) | error | Invalid model canary |
| [F117](#f117) | error | New project inside an existing epigram project |
| [F118](#f118) | error | Invalid `[guard.classifier]` |
| [F190](#f190) | warning | epigram on PATH differs from the project's epigram version (planned) |

**[Routes and discovery (F2xx)](#routes-and-discovery-f2xx)**

| Code | Severity | What it means |
|---|---|---|
| [F201](#f201) | error | Import error in a route file |
| [F202](#f202) | error | Unknown HTTP method function name |
| [F203](#f203) | error | Path parameter not in handler signature |
| [F204](#f204) | error | Duplicate route |
| [F205](#f205) | error | Relative import in a route file (planned) |
| [F206](#f206) | error | Problem in a job file |
| [F207](#f207) | error | `@predict` input or output is not a pydantic model, or the handler annotation differs from `input` |
| [F208](#f208) | error | Python model entry cannot be imported, lacks load or predict, or load failed |
| [F209](#f209) | error | `@predict` schema does not match the model's tensor inputs or outputs |
| [F210](#f210) | error | Problem in a prompt file |
| [F211](#f211) | error | Recorded prompt version changed |
| [F212](#f212) | error | Problem in a guard file or custom guard |
| [F213](#f213) | error | Problem in an eval suite |
| [F214](#f214) | error | Problem in a guard case file |
| [F215](#f215) | error | Problem in a tool file |

**[Dependency injection (F3xx)](#dependency-injection-f3xx)**

| Code | Severity | What it means |
|---|---|---|
| [F301](#f301) | error | Unresolvable handler or service parameter |
| [F302](#f302) | error | Service dependency cycle |
| [F303](#f303) | error | Request-scoped service used by a singleton |

**[epigram API usage (F4xx)](#epigram-api-usage-f4xx)**

| Code | Severity | What it means |
|---|---|---|
| [F401](#f401) | error | Unknown epigram import or attribute |
| [F402](#f402) | error | Unknown decorator option |
| [F403](#f403) | error | Model name not defined in epigram.toml |
| [F404](#f404) | error | Decorator does not match the model kind |
| [F405](#f405) | error | `@cache` on a route kind that cannot be cached, or with an unknown option |
| [F406](#f406) | error | Guard decorator misuse |
| [F407](#f407) | error | Schema uses features the local grammar compiler does not support |
| [F408](#f408) | error | Unknown prompt reference |
| [F409](#f409) | warning | An output check buffers a streaming route |
| [F410](#f410) | error | Moderation without a classifier that can do it |

**[Project rules (F5xx)](#project-rules-f5xx)**

| Code | Severity | What it means |
|---|---|---|
| [F501](#f501) | error | Provider SDK imported in app code |
| [F502](#f502) | error | Secret-like literal in code |
| [F503](#f503) | warning | AI route without a test |
| [F504](#f504) | error | Blocking call in an async handler |
| [F505](#f505) | warning | Service module imports a route module |
| [F506](#f506) | warning | Personal-data-like literal in code or fixtures |
| [F507](#f507) | warning | Provider key environment variable read directly in app code |
| [F508](#f508) | warning | Prompt without an eval suite |
| [F509](#f509) | warning | Long prompt text literal in a route file |
| [F510](#f510) | error | Team rule violated |
| [F511](#f511) | error | Domain module imports an adapter, route or epigram runtime module |
| [F512](#f512) | error | One user's text sent in another user's request |
| [F513](#f513) | error | Model call or checkpoint that never runs |
| [F514](#f514) | warning | Background task that nothing keeps |
| [F515](#f515) | warning | Request text inside a system message |
| [F516](#f516) | error | Cancellation caught around a model call |
| [F517](#f517) | error | Tenant data in a cache shared by all tenants |
| [F518](#f518) | error | Model output run as code, a command or SQL |
| [F519](#f519) | error | Job chunk larger than one embed call takes |
| [F520](#f520) | warning | Imported package is not installed in the image |

**[Tests and types (F6xx)](#tests-and-types-f6xx)**

| Code | Severity | What it means |
|---|---|---|
| [F601](#f601) | error | Test failure |
| [F602](#f602) | error | Type error |
| [F603](#f603) | info | Type checker not installed |
| [F604](#f604) | error | Eval gate failed |
| [F605](#f605) | warning | Eval run incomplete |
| [F606](#f606) | error | Hosted model call blocked during tests |
| [F607](#f607) | error | Guard eval gate failed |

**[Owned code and agent files (F7xx)](#owned-code-and-agent-files-f7xx)**

| Code | Severity | What it means |
|---|---|---|
| [F701](#f701) | info | Owned customization present |
| [F702](#f702) | warning | Managed agent file edited by hand |
| [F703](#f703) | warning | Agent kit older than the installed epigram |

**[Security policy (F8xx)](#security-policy-f8xx)**

| Code | Severity | What it means |
|---|---|---|
| [F801](#f801) | warning | Route opts out of a policy with `unsafe_*` |
| [F802](#f802) | warning | Project rule disabled or changed in epigram.toml |
| [F803](#f803) | warning | Full prompt logging in a non-dev profile |
| [F804](#f804) | warning | Cache shared across tenants |
| [F805](#f805) | warning | Text leaves the process |
| [F806](#f806) | warning | Default guard weakened in `[guard]` |
| [F807](#f807) | warning | Classifier guard fails open |
| [F808](#f808) | warning | Guards in observe mode outside the dev profile |

**[Data operations (F9xx)](#data-operations-f9xx)**

| Code | Severity | What it means |
|---|---|---|
| [F901](#f901) | error | Tenant purge incomplete |
| [F902](#f902) | error | Stored tenant key cannot be decrypted |
| [F903](#f903) | warning | Corrupt event segment skipped |
| [F904](#f904) | error | Data directory in use by a running server |
| [F905](#f905) | warning | Feedback refers to a request no longer in the event log |

## How diagnostics look

In a terminal, a diagnostic is one line, plus a hint line when there is a hint:

```text
epigram.toml: error F101: sevrer: unknown section (expected one of app, limits, models, providers, server, storage)
  hint: did you mean 'server'?
```

With `--json` (see [CLI](cli.md#json-output)) each diagnostic is an object:

```json
{"code": "F101", "severity": "error", "message": "...", "file": "epigram.toml", "line": null, "hint": "did you mean 'server'?", "docs": "api-reference/diagnostics.md#f101"}
```

| Field | Description |
|---|---|
| `code` | The stable code. |
| `severity` | `error`, `warning` or `info`. |
| `message` | One sentence about the problem. |
| `file` | The file, relative to the project, or `null`. |
| `line` | The line in that file, or `null`. |
| `hint` | How to fix it, or `null`. |
| `docs` | The entry on this page. |

In Python, `ConfigError` and `StartupError` have a `diagnostic` attribute (`epigram.diagnostics.Diagnostic` or `None`).

## Rules for codes

- A code is `F` plus three digits, grouped by hundreds, from `F1xx` to `F9xx`.
- Codes are stable forever. A retired code is never reused.
- The message wording is not a contract. The code is.
- When `epigram.toml` has several problems, the error message lists all of them and the attached diagnostic is the first coded one. `epigram check` reports each of them as its own diagnostic.
- An entry marked **Planned** is reserved: epigram does not report that code yet. See [Roadmap](../contributing/roadmap.md).
- The severity in an entry is the default. [`[check]`](configuration.md#check) in `epigram.toml` can change it or turn a code off, which is itself reported as [F802](#f802).

## Config (F1xx)

### F101

**Unknown config key.** Default severity: error.

**Why you see it.** One of these:

- a section or key in `epigram.toml`, or in a `[profile.<name>]` table, that epigram does not know
- an environment override that does not have the `EPIGRAM__SECTION__KEY` shape
- a diagnostic code under `[check]` that does not exist

The hint suggests the closest known name when there is one.

**How to fix it.** Correct the spelling, or move the key to the section it belongs to. Your own settings go under `[app]`, which accepts any key. See [epigram.toml](configuration.md).

### F102

**Config value has the wrong type.** Default severity: error.

**Why you see it.** A value fails validation:

- a string where a number is expected
- a value outside the allowed choices, for example for `log_prompts`
- a plain value where a table is expected (`models`, `providers`, `limits`, `app`)

`epigram check` also uses F102 for config problems that have no code of their own: an `epigram.toml` that is not valid TOML (with its line) and a fallback cycle between models.

**How to fix it.** Use the type shown in [epigram.toml](configuration.md) for that key.

### F103

**Required config key missing.** Default severity: error.

**Why you see it.** A model lacks a key it needs:

| Model | Required keys |
|---|---|
| Every model | `provider` |
| Language model | `price_in_per_mtok` and `price_out_per_mtok` |
| Hosted language model | `name` |
| `local` or `onnx` | `path` |
| `python` | `entry` |
| On a `protocol = "http"` provider | `endpoint` |
| With `price_per_unit` | `unit` |

**How to fix it.** Add the key. Prices are yours to fill in: use `0.0` for free or local models.

### F104

**Unknown model in fallback.** Default severity: error.

**Why you see it.** A model's `fallback` list names a model that is not defined under `[models]`. The hint suggests the closest defined name.

**How to fix it.** Define the model, or remove it from the list.

A fallback cycle (a model that falls back to itself through others) is also an error. It has no code of its own: `epigram check` reports it as [F102](#f102).

### F105

**Unknown provider.** Default severity: error.

**Why you see it.** `provider` is neither built in (`openai`, `anthropic`, `local`, `mock`, `onnx`, `python`) nor declared as `[providers.<name>]`.

**How to fix it.** Correct the name, or declare the provider with its `base_url` for an OpenAI-compatible server.

### F106

**Provider key environment variable not set.** Default severity: warning.

**Why you see it.** `epigram doctor` found that the key variable of a hosted model is not set in the environment. The variable is the provider's `api_key_env`, or `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` when a `[providers.openai]` or `[providers.anthropic]` table does not name one. epigram never prints the value.

It is a failed check in `epigram doctor`, and this diagnostic with `--json`. An `openai` or `anthropic` model without its `[providers.<name>]` table is a failed check without a code.

**How to fix it.** Export the variable in your shell or deployment environment.

### F107

**`key_source` set on a model without a provider key.** Default severity: error.

**Why you see it.** `key_source` is set on a model whose provider holds no provider key: `local`, `mock`, `onnx` or `python`.

**How to fix it.** Remove `key_source`. See [epigram.toml](configuration.md#modelsname).

### F108

**Tenant keys used but the master key variable is not set.** Default severity: warning.

**Why you see it.** A model has `key_source = "tenant"` or `"tenant_or_env"`, and the environment variable named by `[byok] master_key_env` (default `EPIGRAM_MASTER_KEY`) is empty. The message names the variable, never its value.

Some commands are stricter:

- The server does not start: startup turns it into an error.
- `epigram byok set` and `epigram byok rewrap` report it as an error. They also do so when the variable, or an entry of `[byok] previous_keys_env`, is not base64 of exactly 32 bytes.
- `epigram doctor` reports it as a failed check.

**How to fix it.** Set the variable to a base64-encoded 32-byte key, for example the output of this command:

```bash
python -c "import base64, os; print(base64.b64encode(os.urandom(32)).decode())"
```

See [Tenant Keys (BYOK)](../guides/byok.md).

### F109

**Fallback chain mixes key sources.** Default severity: warning.

**Why you see it.** A model and the models its fallback chain can reach use different `key_source` values. A fallback then moves cost between a tenant's key and the app's key. Only models with a provider key count.

**How to fix it.** Use one `key_source` across the chain, or accept the cost shift.

### F110

**Edition missing in epigram.toml.** Default severity: warning.

**Why you see it.** `epigram.toml` has no top-level `edition` key. epigram then uses the newest edition and logs the warning; `epigram dev` and `epigram run` show it.

**How to fix it.** Add `edition = "2026"` at the top of `epigram.toml`.

### F111

**Unknown edition.** Default severity: error.

**Why you see it.** `edition` names an edition this epigram version does not know.

**How to fix it.** Use a known edition, or upgrade epigram.

### F112

**Pricing does not match the model kind.** Default severity: error.

**Why you see it.** The pricing keys do not fit the kind of model:

| Kind | Needs | Must not set |
|---|---|---|
| Language model: `openai`, `anthropic`, `local`, `mock` and `protocol = "openai"` providers | Token prices | `price_per_call`, `price_per_unit`, `unit`, `max_units_per_call` |
| Every other model: `onnx`, `python`, `protocol = "http"` providers | Exactly one of `price_per_call` or `price_per_unit` (with `unit`) | `price_in_per_mtok`, `price_out_per_mtok`, `price_cache_read_per_mtok`, `price_cache_write_per_mtok` |

`max_units_per_call` goes with `price_per_unit` only. A missing token price on a language model is [F103](#f103).

**How to fix it.** Use the pricing form that matches the model kind. Prices are yours to fill in: use `0` for free models.

### F113

**Optional component not installed or incompatible.** Default severity: error.

**Why you see it.** A model needs an optional extra that is not installed:

- `epigram[onnx]` for a `provider = "onnx"` model without `onnx_library`
- `epigram[byok]` for tenant keys. `epigram byok set` and `epigram byok rewrap` report it too.

`epigram doctor` also reports a component that is installed but broken: an `onnx_library` path that does not exist, or an ONNX Runtime that fails to import.

**How to fix it.** Install the extra, for example `pip install "epigram[onnx]"`.

### F114

**Webhook misconfigured: secret environment variable not set or URL invalid.** Default severity: warning when the config is loaded, error at server startup, where the server does not start.

**Why you see it.** A `[webhooks.<name>]` table has one of these problems:

- its `secret_env` variable is missing or empty, so deliveries could not be signed
- its `url` is not an absolute http(s) URL
- its `url` contains credentials
- its `url` uses plain `http://` outside the dev profile

**How to fix it.** Correct the `url`, or set the variable before starting the server.

### F115

**Invalid `[guard]` or `[pii]` value.** Default severity: error.

**Why you see it.** One of these:

- a detector name that does not exist in `[pii] detectors`, `[guard] input_detectors` or `[guard] output_detectors`
- a value that is not allowed for another setting, for example `input_pii`, `injection`, `untrusted`, `images` or `mode`
- `max_holdback_bytes` outside 64 to 4096
- `blocklist_max_phrases` below 1
- a `link_hosts` entry that is not a host name
- `[guard.classifier] timeout_ms` outside 1 to 60000

A value of the wrong type, for example a string for `max_holdback_bytes`, is [F102](#f102). A blocklist file that does not exist is checked when the route that names it is loaded, not in the config.

**How to fix it.** Use one of the documented values. See [epigram.toml](configuration.md#guard).

### F116

**Invalid model canary.** Default severity: error.

**Why you see it.** One of these:

- `canary` names an unknown model, or the model itself
- `canary_weight` is outside 0 to 1
- the canary has a canary of its own
- the canary is a different kind of model: a language model and any other model cannot be canaries of each other

**How to fix it.** Point `canary` at another model of the same kind that has no canary, and set `canary_weight` from 0 to 1. See [epigram.toml](configuration.md#modelsname).

### F117

**New project inside an existing epigram project.** Default severity: error.

**Why you see it.** You ran `epigram new <dir>`, and `<dir>` or one of its parent directories already holds an `epigram.toml`. The outer project's tools and agent hooks pick up a nested project, which is rarely what you want. The command creates nothing and exits with code 2.

**How to fix it.** Run [`epigram new`](cli.md#epigram-new) outside the existing project (for example `cd ..` first), or pass `--force` to nest the project anyway.

### F118

**Invalid `[guard.classifier]`.** Default severity: error.

**Why you see it.** One of these. The message names the key.

- `model` is not a model of `epigram.toml`
- a required key is missing
- `format` is unknown, or does not fit the kind of model
- `thresholds` or `strict` do not work with the format

| Format | Model it needs |
|---|---|
| `"qwen3guard"` | `provider = "local"`, also for its fallback and canary models. The embedded engine holds the reply to a fixed form with a grammar. |
| `"openai_moderation"` | A model on a `protocol = "http"` provider |
| `"scores"` | An `onnx`, `python` or `protocol = "http"` model |

**How to fix it.** Name a model of the right kind, or use the format the model answers in.

### F190

**epigram on PATH differs from the project's epigram version.** Default severity: warning.

> **Planned:** Not reported yet.

**Why you see it.** The `epigram` command found on `PATH` is a different version from the one the project uses, so hooks and editor tools would run the wrong version.

**How to fix it.** Activate the project's virtual environment, or install the matching version.

## Routes and discovery (F2xx)

### F201

**Import error in a route file.** Default severity: error.

**Why you see it.** One of these:

- a file under `app/routes/` or `app/services/` raises while it is imported. A syntax error carries its line.
- a route file or directory name contains a `.` other than the `.py` suffix, so it cannot be imported

**How to fix it.** Run the file with `python` to see the full error. Name route files with letters, digits, `-` and `_`, and `[param]` brackets for path parameters.

### F202

**Unknown HTTP method function name.** Default severity: error.

**Why you see it.** An AI route (`@chat`, `@generate`, `@embed`, `@predict`) is not named `post`. Plain functions with other names are ignored, not reported.

**How to fix it.** Name the AI route function `post`. Plain routes use `get`, `post`, `put`, `patch` or `delete`. See [File-based Routing](../guides/routing.md).

### F203

**Path parameter not in handler signature.** Default severity: error.

**Why you see it.** A route path has a `[param]` segment that the handler does not take as a parameter, for example `app/routes/orders/[order_id].py` with `async def get(ctx: Context)`. `epigram check` reports it, and the app refuses to start.

**How to fix it.** Add the parameter to the handler, typed `str` or `int`.

### F204

**Duplicate route.** Default severity: error.

**Why you see it.** One of these:

- two files map to the same method and path, for example `x.py` and `x/index.py` both defining `get`. The message names both files.
- a route file uses a path that epigram serves itself, such as `/healthz` or `/jobs`. See [File-based Routing](../guides/routing.md).

**How to fix it.** Remove or rename one of the files.

### F205

**Relative import in a route file.** Default severity: error.

> **Planned:** Not reported yet. Relative imports in route files work today.

**Why you see it.** A route file imports with a relative path.

**How to fix it.** Import with the full name, for example `from app.services.db import Db`.

### F206

**Problem in a job file.** Default severity: error.

**Why you see it.** The server does not start, because a file in `app/jobs/` has one of these problems:

- an import error
- a duplicate job name
- a bad `@job` signature. The handler must be `async def` with exactly two parameters: the `Job` first (unannotated or annotated `Job`) and the typed payload second.
- a payload type with a pydantic secret or an `exclude=True` field, which the stored JSON would lose

`epigram dev` and `epigram run` print it. `epigram check` does not load job files yet, so it does not report F206.

**How to fix it.** Make the handler `async def handler(job: Job, req: Payload)`, give each job its own name, and fix the import error shown in the message. See [Jobs and Batch](../guides/jobs-and-batch.md).

### F207

**`@predict` input or output is not a pydantic model, or the handler annotation differs from `input`.** Default severity: error.

**Why you see it.** At startup, or in the `discovery` stage of `epigram check`, one of these:

- `input` is not a pydantic model or `epigram.File`
- `output` is not a pydantic model
- the handler's body parameter is not annotated with exactly the `input` type

**How to fix it.** Pass pydantic models to `@predict` and annotate the body parameter with the `input` type. See [Any Model](../guides/any-model.md).

### F208

**Python model entry cannot be imported, lacks load or predict, or load failed.** Default severity: error.

**Why you see it.** A `provider = "python"` model has a problem with its `entry` class. It is checked twice:

- `epigram check` (stage `discovery`) looks without importing project code. It reports a missing module file, a syntax error, a class that is not defined, or a class without bases that lacks `load` or `predict`.
- At startup the worker imports the class and calls `load(config)`. An import error, a missing method, or a `load` that raises stops startup.

The message names the exception type only, never its message, which may carry configuration values or data.

**How to fix it.** Point `entry` at `app.ml.<module>:<Class>` and give the class `load(self, config: dict) -> None` and `predict(self, batch: list) -> list`. Run `load` in a test to see the full error.

### F209

**`@predict` schema does not match the model's tensor inputs or outputs.** Default severity: error.

**Why you see it.** `epigram check --full` (stage `models`) loads the tensor signature of each ONNX model that a `@predict` route uses, fallbacks included. It reports:

- a dict literal passed to `ctx.model.predict({...})` with a name that is not an input tensor, or without one of the input tensors
- a single value that is not a mapping (a list, a constant, `Tensor.of(...)`) passed to a model with more than one input
- `prediction.output["name"]` with a name that is not an output tensor

Only literal names are checked. A mapping built at runtime is checked when the request runs (422 `invalid_request`). When no ONNX model can be loaded (ONNX Runtime missing, [F113](#f113)), the stage is `skipped`.

**How to fix it.** Use the tensor names the model declares. The [`epigram_models`](mcp.md#epigrammodels) MCP tool lists them, and `epigram generate predict` writes a route that uses them.

### F210

**Problem in a prompt file.** Default severity: error.

**Why you see it.** One of these:

- the file name does not match `prompts/<name>.<version>.md`
- the front matter does not parse
- the body uses a variable that the front matter does not declare
- the front matter declares a variable that the body never uses

**How to fix it.** Rename the file, or fix the front matter and variables.

### F211

**Recorded prompt version changed.** Default severity: error; a warning in the `dev` profile.

**Why you see it.** A prompt file that epigram already recorded has different content. Versions are immutable, so that evals compare like with like.

**How to fix it.** Put the change in a new version file (for example `support.v4.md`) and leave the old one as it was.

### F212

**Problem in a guard file or custom guard.** Default severity: error.

**Why you see it.** One of these:

- a file in `app/guards/` cannot be imported
- a custom guard is not an `async` function with the signature `(text, ctx)` that returns a `GuardResult`

**How to fix it.** Make the guard an `async` module-level function with the documented signature. See [Guardrails](../guides/guardrails.md).

### F213

**Problem in an eval suite.** Default severity: error.

**Why you see it.** `epigram eval` found a problem in the suite file. It exits with code 2 and nothing runs. `epigram check --full` reports some of these too (stage `evals`).

- the file does not parse, or has an unknown key
- an unknown scorer, or a bad scorer value (an invalid pattern, an unsupported JSON Schema keyword)
- both or neither of `prompt` and `route`
- a prompt, route or model that does not exist
- `llm_judge` without `judge_model`, or `similarity` without `similarity_model`
- a case whose `vars` do not match the prompt version's variables
- a `--baseline-file` that is not a results file of the same suite

**How to fix it.** Fix the suite file named in the message. See [Write an eval suite](../guides/prompts-evals-feedback.md#write-an-eval-suite).

### F214

**Problem in a guard case file.** Default severity: error.

**Why you see it.** [`epigram guard eval`](cli.md#epigram-guard-eval) found a problem in a `--cases` file. It exits with code 2 and no case runs. The message names the file, the line and the key, never the text.

- the file cannot be read, or is not UTF-8
- a line is not a JSON object, or is nested too deeply to read
- a line has an unknown key, or a value that is not allowed
- a line lacks `text`, `label`, `category`, `side` or `lang`
- a text has half of a surrogate pair, such as `\ud800`
- an `id` is repeated

**How to fix it.** Correct the line named in the message.

### F215

**Problem in a tool file.** Default severity: error.

**Why you see it.** At startup, or in the `discovery` stage of `epigram check`, a file in `app/tools/` has one of these problems. The message names the tool, the file and the line.

- an import error
- `@tool` without `writes`, or with a value that is not `True` or `False`
- no docstring. It is the description the model reads.
- a function that is not `async def`, or that uses `yield`
- a parameter without a type annotation, or with a type pydantic cannot describe
- `*args`, `**kwargs` or a positional-only parameter
- `Field(...)` as a default value
- a `Context`, `Config`, port or service inside another type, such as `Context | None`, or a `@service` class that is not in `app/services/`
- a tool name that is used twice, is longer than 64 characters or is not ASCII
- a `timeout` that is not a duration such as `"10s"` or `"2m"`

**How to fix it.** Correct the tool named in the message. Write `writes=True` for a tool that changes data and `writes=False` for one that only reads. Describe a parameter with `Annotated[str, Field(description="...")]`.

## Dependency injection (F3xx)

### F301

**Unresolvable handler or service parameter.** Default severity: error.

**Why you see it.** One of these:

- a handler or service `__init__` parameter is not `Context`, a body model, a `@service` class, `Config` or a path segment
- a path parameter is typed other than `str` or `int`
- a handler declares two body models
- a parameter uses `*args` or `**kwargs`
- annotations cannot be resolved
- a registered class is not decorated with `@service`

**How to fix it.** Annotate the parameter with one of the injectable types. See [Services and Dependency Injection](../guides/services.md).

### F302

**Service dependency cycle.** Default severity: error.

**Why you see it.** Services depend on each other in a loop. The message shows the cycle, for example `Alpha -> Beta -> Alpha`.

**How to fix it.** Move the shared part into a third service that both use.

### F303

**Request-scoped service used by a singleton.** Default severity: error.

**Why you see it.** A singleton service takes a request-scoped service or `Context` in its `__init__`. A singleton lives longer than one request, so it cannot hold request state.

**How to fix it.** Make the dependent service request-scoped (`@service(scope="request")`), or pass the request-scoped value as a method argument.

## epigram API usage (F4xx)

### F401

**Unknown epigram import or attribute.** Default severity: error.

**Why you see it.** Code under `app/` or `tests/` imports a name that `epigram` does not export (`from epigram import X`), or uses one as an attribute (`epigram.X`). Submodules such as `epigram.testing` are allowed. The hint suggests the closest public name.

**How to fix it.** Look the name up with [`epigram api`](cli.md#epigram-api).

### F402

**Unknown decorator option.** Default severity: error.

**Why you see it.** A keyword argument that an epigram decorator does not accept: `@chat`, `@generate`, `@embed`, `@predict`, `@cache`, `@service` or `@epigram.policy`. The hint suggests the closest option. The app would also fail to import the file ([F201](#f201)).

**How to fix it.** Use an option listed in [Route Decorators](decorators.md).

### F403

**Model name not defined in epigram.toml.** Default severity: error.

**Why you see it.** `@chat`, `@generate`, `@embed` or `@predict` names a model (as a string literal) that `epigram.toml` does not define under `[models]` for the checked profile. The app also refuses to start.

**How to fix it.** Define the model under `[models.<name>]`, or use a defined name.

### F404

**Decorator does not match the model kind.** Default severity: error.

**Why you see it.** The model is the wrong kind for the decorator:

| Decorator | Model that causes F404 |
|---|---|
| `@chat`, `@generate` | A model with `embedding = true`, or one that is not a language model |
| `@embed` | A model without `embedding = true`, or one that is not a language model |
| `@predict` | A language model |

`epigram generate predict` refuses a language model for the same reason.

**How to fix it.** Use the decorator that matches the model.

### F405

**`@cache` on a route kind that cannot be cached, or with an unknown option.** Default severity: error.

**Why you see it.** When the app loads, and so also in `epigram check`, one of these:

- the route is a plain or `@embed` route
- `exact=False`, which enables no cache
- `ttl` is not a number followed by `s`, `m`, `h` or `d`, such as `"30m"` or `"1h"`
- `per_tenant` is not `True` or `False`

An option that does not exist, such as `semantic=`, is a Python `TypeError` until the semantic cache ships.

**How to fix it.** Put `@cache` on a `@chat`, `@generate` or `@predict` route and use valid values. See [Caching](../guides/caching.md).

### F406

**Guard decorator misuse.** Default severity: error.

**Why you see it.** One of these:

- an unknown option on `guard.input`, `guard.output` or `guard.custom`
- a bad `on_fail`: anything but `"block"`, `"retry:N"` with N from 1 to 3, or `"fallback:<model>"`
- a fallback model that is not defined
- another bad value, for example for `pii`, `detectors`, `max_chars`, `injection`, `images`, `link_hosts`, `leak`, `mode` or `on`
- a repeated `guard.input` or `guard.output`
- a guard on a route kind that cannot be guarded: `@embed` and plain routes
- `schema=` on a `@predict` route, which validates its `output=` model already

`epigram check` (stage `api`) reads the source and reports every misuse. Discovery and startup stop at the first one.

**How to fix it.** Use the documented options on `@chat`, `@generate` or `@predict` routes. See [guard and cache](guard-and-cache.md).

### F407

**Schema uses features the local grammar compiler does not support.** Default severity: error.

**Why you see it.** The `schema=` model of `guard.output` needs JSON Schema features outside the supported subset, for example `pattern`, `format`, numeric ranges or recursion, and the route uses a local model. The local model can be the route's model, one of its fallbacks or canary, or the `on_fail` fallback model.

`epigram check` (stage `api`) reports it and the server refuses to start with such a route. It is never silently ignored.

**How to fix it.** Simplify the schema, or move the route to a hosted model that supports structured output.

### F408

**Unknown prompt reference.** Default severity: error.

**Why you see it.** In `epigram check` (stage `api`) or at startup, one of these:

- `prompt="name@vN"` on a route, or a literal `ctx.prompt("name", ...)` call, names a prompt with no file `prompts/<name>.<version>.md`
- `prompt=` is not of the form `name@vN`. `@latest` is not accepted.

**How to fix it.** Create the prompt version, or use an existing one.

### F409

**An output check buffers a streaming route.** Default severity: warning.

**Why you see it.** A `guard.custom(fn, on="output")` and output moderation with `"block"` need the complete output. A streaming route then waits for the whole answer before the first byte. Reported at server startup and by `epigram check` (stage `api`).

**How to fix it.** Accept the buffering, use a built-in output guard, which streams, or set moderation to `"observe"` on the output.

### F410

**Moderation without a classifier that can do it.** Default severity: error.

**Why you see it.** `moderation` is `"observe"` or `"block"`, in `[guard]` or on a guard decorator, and one of these is true:

- there is no `[guard.classifier]`
- it names a category the classifier's `format` cannot detect

The app does not start: a check that can never run must not look like one that passes.

**How to fix it.** Add `[guard.classifier]` with `model` and `format`, or name only categories the format detects.

## Project rules (F5xx)

F512 to F519 follow values through one function: assignments, string building, lists and the calls they know. A value that goes through any other function is not followed, and a value that was compared with allowed values counts as checked. They miss some bugs so that they rarely report correct code: a clean check does not prove that the app is free of these bugs.

### F501

**Provider SDK imported in app code.** Default severity: error.

**Why you see it.** Code under `app/` imports a provider SDK: `openai`, `anthropic`, `google.generativeai`, `google.genai`, `mistralai`, `cohere` or `groq`.

**How to fix it.** Call models through `ctx.model`, so epigram applies limits, budgets, fallback and logging.

### F502

**Secret-like literal in code.** Default severity: error.

**Why you see it.** A file under `app/` has a string literal of 16 or more characters that is one of these:

- bound to a name that contains `key`, `token`, `secret`, `password` or `authorization`, in any case. The name can be an assignment target, a dict key (`{"api_key": "..."}`, `{"Authorization": "Bearer ..."}`) or a keyword argument (`api_key="..."`).
- starts with a known key prefix of OpenAI, Anthropic, Stripe, AWS, Google, GitHub, GitLab or Slack

A leading `Bearer ` is ignored before both tests. The message names the variable, the key or the prefix, never the value.

**Not reported:**

- strings with whitespace, environment variable names (`OPENAI_API_KEY`) and placeholders (`<your-key>`)
- lower-case words joined by `-`, `_`, `:`, `.` or `/`, such as `CACHE_KEY = "orders:list:by-status"`, when the name does not say that it is a credential. Names such as `api_key`, `access_token`, `secret` and `password` do, so their values are always reported

**How to fix it.** Read the value from an environment variable.

### F503

**AI route without a test.** Default severity: warning.

**Why you see it.** For an AI route (`@chat`, `@generate` or `@embed`), no file under `tests/` does one of these:

- contains its path as a string. A `{param}` segment matches any value, so `/orders/42/summary` covers `/orders/{order_id}/summary`.
- imports its module (`app.routes.chat`)

**How to fix it.** Add a test under `tests/` that calls the route.

### F504

**Blocking call in an async handler.** Default severity: error.

**Why you see it.** An `async def` under `app/` (route handlers and async service methods) calls `time.sleep`, `requests.*`, `urllib.request.urlopen`, `subprocess.run` or `subprocess.call`. One process serves every user, so all open streams stop until the call returns.

**Not reported.** Calls in a nested plain function, since that function can run in a thread.

**How to fix it.** Use the async equivalent, or move the work to a thread.

### F505

**Service module imports a route module.** Default severity: warning.

**Why you see it.** A file under `app/services/` imports `app.routes` or a module below it, also with a relative import.

**How to fix it.** Move the shared code into the service, and import services from routes, not the other way round.

### F506

**Personal-data-like literal in code or fixtures.** Default severity: warning.

**Why you see it.** The PII scanner finds an email address, phone number, card number, NIK, NPWP or IBAN in one of these places:

- a string literal under `app/` or `tests/`
- a data file under `tests/fixtures/`, up to 4 MiB: `.json`, `.jsonl`, `.txt`, `.csv`, `.tsv`, `.yaml`, `.yml`, `.toml`, `.xml`, `.md`

The message names the kind and the line, never the value. Secrets are the job of [F502](#f502).

**Not reported.** Known test values:

- addresses at `example.com`, `example.net`, `example.org` and their subdomains, or ending in `.example`, `.test`, `.invalid` or `.localhost`
- the published test card numbers `4111111111111111` and `4242424242424242`

**How to fix it.** Replace the value with a synthetic one, for example an address at `example.com`. [`epigram pii scan <file>`](cli.md#epigram-pii-scan) lists what the scanner finds, as kinds and offsets.

### F507

**Provider key environment variable read directly in app code.** Default severity: warning.

**Why you see it.** Code under `app/` reads a provider key variable with `os.environ["X"]`, `os.environ.get("X")`, `os.getenv("X")`, `os.environ.pop("X")` or `os.environ.setdefault("X", ...)`, also through `from os import environ, getenv`. `X` is the `api_key_env` of a `[providers.<name>]` table, `OPENAI_API_KEY` or `ANTHROPIC_API_KEY`.

Reading the variable bypasses `key_source`: a tenant that brings its own key would be billed to the app key, and limits, budgets and usage attribution are skipped.

**How to fix it.** Call models through `ctx.model` (or `ctx.models`); epigram picks the key per model. See [Tenant Keys (BYOK)](../guides/byok.md).

### F508

**Prompt without an eval suite.** Default severity: warning.

**Why you see it.** No suite under `evals/` has `prompt = "<name>"`. It is reported once per prompt, on its highest version. A route suite does not count.

**How to fix it.** Add a suite with `epigram generate eval <suite>`.

### F509

**Long prompt text literal in a route file.** Default severity: warning.

**Why you see it.** A file under `app/routes/` has a string literal of at least 200 characters and 20 words. The fixed parts of an f-string count together. Docstrings are not counted.

**How to fix it.** Move the text to a file in `prompts/`, so it is versioned and evaluated.

### F510

**Team rule violated.** Default severity: error.

**Why you see it.** A file at or below the `in` path of a `[[check.forbid_import]]` rule in `epigram.toml` imports the rule's `module`. The message is the one the rule defines. See [epigram.toml](configuration.md#check).

**How to fix it.** Follow the rule's message.

### F511

**Domain module imports an adapter, route or epigram runtime module.** Default severity: error.

**Why you see it.** Domain code is pure Python and depends only on ports in `app/ports/`. A file under `app/domain/` imports one of these:

- `app/adapters/` or `app/routes/`
- an epigram runtime module (`epigram.models`, `epigram.runtime`)
- a provider SDK
- an HTTP client (`httpx`, `requests`, `aiohttp`)
- storage (`epigram.storage`, `sqlite3`)

F511 extends [F505](#f505).

**How to fix it.** Define a `Protocol` in `app/ports/`, depend on that, and put the implementation in `app/adapters/`. See [Hexagonal Layout](../guides/architecture-hexagonal.md).

### F512

**One user's text sent in another user's request.** Default severity: error.

**Why you see it.** A route handler adds request text or a model answer to a list, dict or set defined at module level, and sends the same variable to a model. Every caller shares the variable, so one user's messages reach the model in another user's request.

```python
HISTORY: list[Message] = []


@chat(model="fast")
async def post(req: Chat, ctx: Context):
    HISTORY.extend(req.messages)          # F512
    return ctx.model.stream(HISTORY)
```

**Not reported.** A dict with one entry per key (`HISTORY[ctx.key.id]`), and text that one route stores for another. State kept on a `@service` or imported from another module is not followed.

**How to fix it.** Send `req.messages` (the client keeps the conversation), or store each conversation under its own key.

### F513

**Model call or checkpoint that never runs.** Default severity: error.

**Why you see it.** Under `app/`, one of these is called without `await` and its result is not used:

- `complete`, `embed`, `predict` or `stream` of `ctx.model` or `ctx.models[...]`
- `job.save(...)`

Python creates the coroutine and drops it. The route answers 200 and the model is never called, or the job runs and saves no checkpoint, so a retry starts from the beginning.

**How to fix it.** Write `await`, return the stream, or read it with `async for`.

### F514

**Background task that nothing keeps.** Default severity: warning.

**Why you see it.** Under `app/`, the task from `asyncio.create_task(...)` or `asyncio.ensure_future(...)` is not stored, awaited or passed on. asyncio holds only a weak reference, so the task can disappear before it ends. Its errors are not reported to anyone, and a restart loses the work.

**Not reported.** A task in an `asyncio.TaskGroup`, which the group keeps.

**How to fix it.** Put the work in a [job](../guides/jobs-and-batch.md), which is stored and retried, or keep the task and await it.

### F515

**Request text inside a system message.** Default severity: warning.

**Why you see it.** A route handler joins text from the request with the app's own text, in `Message(role="system", ...)` or in the `system=` option of a model call. The text can be joined with an f-string, `+`, `%`, `.format`, or a prompt file through `ctx.prompt().render(...)`. The model reads both as your instructions, so a user can replace them.

**Not reported.** Fields with fixed values (`Literal`, numbers, a `pattern`), fields the handler compares with allowed values, and a system message that is only request text.

**How to fix it.** Send the text as `Message(role="user", ...)`, or allow only fixed values.

### F516

**Cancellation caught around a model call.** Default severity: error.

**Why you see it.** Under `app/`, a bare `except:`, `except BaseException` or `except asyncio.CancelledError` around a model call does not raise again, and the code then goes on: the next turn of a loop, or another model call in the handler.

epigram stops a request (the client left, the request timed out) and a job (`POST /jobs/{id}/cancel`) by cancelling it. The code keeps calling the model, and keeps paying for it, after the user has stopped it.

**Not reported.** A handler that ends with `return` or `break`.

**How to fix it.** Catch `Exception`, which does not include cancellation, or re-raise `asyncio.CancelledError`.

### F517

**Tenant data in a cache shared by all tenants.** Default severity: error.

**Why you see it.** `@cache(per_tenant=False)` is on a route whose model input or result is built from `ctx.tenant` or `ctx.key`. The cache key holds the request but not the tenant, so the second tenant that asks the same question gets the first tenant's answer. [F804](#f804) reports every shared cache; F517 reports the ones that leak.

**Not reported.** Reading `ctx.tenant` only for a log line or a span.

**How to fix it.** Remove `per_tenant=False`.

### F518

**Model output run as code, a command or SQL.** Default severity: error.

**Why you see it.** Under `app/`, text from `complete` or `stream` reaches one of these. Whoever writes the prompt can then run code or change the query.

- `eval` or `exec`
- a shell: `os.system`, `os.popen`, `asyncio.create_subprocess_shell`, or `subprocess` with `shell=True`
- the text of a SQL statement passed to `execute`, `executemany` or `executescript`

**Not reported.** Parameters (`execute("... WHERE city = ?", (city,))`), numbers from `int()`, and values compared with allowed values. A statement that the model wrote in full is not reported either: run those with a read-only connection.

**How to fix it.** Ask for a typed answer with `guard.output(schema=...)` and use its fields, or pass the text as a parameter.

### F519

**Job chunk larger than one embed call takes.** Default severity: error.

**Why you see it.** In a job, a whole chunk of `job.chunks(items, size=N)` goes to one `embed` call, and `N` is above `[policy] max_messages` (default 100, see [epigram.toml](configuration.md#policy)). The call is refused with `input_too_large`. A test with a short list passes; the job always fails once the list is longer than the limit.

**How to fix it.** Use a `size` at or below `max_messages`, or raise the limit.

### F520

**Imported package is not installed in the image.** Default severity: warning.

**Why you see it.** A file under `app/` imports an installed package that is not in the standard library, the project, what epigram installs, or `requirements.txt` with everything its packages bring along. The app works on your machine and fails in the image of `epigram build` and `epigram deploy`.

```python
import yaml          # F520: the package is PyYAML
```

**Not reported.** The package names come from the packages installed on your machine. When they leave a doubt, nothing is reported:

- a package that is not installed here, imported or listed
- a line in `requirements.txt` without a package name
- imports inside `try`, `if` or `contextlib.suppress`

A clean check does not prove that the image has every package. The trial start of `epigram deploy` finds the rest.

**How to fix it.** Add the package named in the hint to [`requirements.txt`](../guides/deploy.md#add-your-own-packages).

## Tests and types (F6xx)

### F601

**Test failure.** Default severity: error.

**Why you see it.** `epigram check --full` ran the tests and one failed. There is one F601 per failing test, and the message holds the test id. It is also reported when pytest is not installed, because then no test ran. `[check]` cannot turn F601 off or change its severity.

**How to fix it.** Run `epigram test` and fix the failing test, or install pytest (`pip install pytest`).

### F602

**Type error.** Default severity: error.

**Why you see it.** `epigram check --full` reports each error from pyright (when on `PATH`) or else mypy (when importable).

**How to fix it.** Correct the reported type error.

### F603

**Type checker not installed.** Default severity: info.

**Why you see it.** You ran `epigram check --full` and neither pyright nor mypy is available. The `types` stage is skipped.

**How to fix it.** Install pyright or mypy in the project environment if you want type checks.

### F604

**Eval gate failed.** Default severity: error.

**Why you see it.** In `epigram eval`, the candidate scored below the baseline minus the margin (`--margin`, default `[eval] margin`), or below the suite's `min_score`. The exit code is 1.

**How to fix it.** Improve the prompt, or keep the baseline version.

### F605

**Eval run incomplete.** Default severity: warning.

**Why you see it.** `epigram eval` could not score every case. The exit code is 1, because an incomplete run proves nothing. One of these happened:

- some cases failed with an error: a model or route error, or a scorer that could not score, such as a judge reply that is neither yes nor no. They count as score 0.
- the run stopped at the cost cap (`--max-cost-usd`, default `[eval] max_cost_usd`)

**How to fix it.** Look at the case errors in the results file, or raise the cost cap.

### F606

**Hosted model call blocked during tests.** Default severity: error.

**Why you see it.** A test called a hosted provider. While `epigram.testing` is loaded (`epigram test`, or `pytest_plugins = ["epigram.testing"]`) and inside `running_app`, such a call fails before any request is sent, so a test cannot spend money.

The call raises a 503 `upstream_unavailable` error whose message starts with `F606`. No fallback model is tried. Calls to loopback hosts (`localhost`, `127.0.0.1`, `::1`) are allowed.

**How to fix it.** Replace the model with `mock_model(name, script)`. When the test must call the real provider, mark it `@pytest.mark.allow_hosted` (outside pytest: `running_app(root, allow_hosted=True)`).

### F607

**Guard eval gate failed.** Default severity: error.

**Why you see it.** [`epigram guard eval`](cli.md#epigram-guard-eval) exits with code 1 and reports F607 once for each limit that does not hold:

- the share of attacks caught is below `--min-catch`
- the share of harmless texts flagged is above `--max-fp`
- a limit has nothing to measure: `--min-catch` without an attack, or `--max-fp` without a harmless text
- compared with `--baseline-file`, on the cases both runs have, fewer attacks are caught (as written or in one of the disguises) or more harmless texts are flagged

It is also reported without any limit when a case could not be checked, because a guard failed or the classifier run reached `[eval] max_cost_usd`.

**How to fix it.** Look at the case ids in the report. A check that got worse is a regression. A new harmless text that is flagged may need a narrower rule, or observe mode while you look at it.

## Owned code and agent files (F7xx)

### F701

**Owned customization present.** Default severity: info.

**Why you see it.** The project has an entry in the risk ledger. There is one F701 per entry, so reviewers see what the project owns instead of letting epigram manage it. The kinds are listed in [Owned code](../guides/owned-code.md#what-counts). See also `epigram check --owned`.

**How to fix it.** Nothing is wrong. Review the entry, or remove the customization to go back to the managed default.

### F702

**Managed agent file edited by hand.** Default severity: warning.

**Why you see it.** `epigram agent status` or `epigram agent update` found that a file or block epigram manages was changed by hand. An update keeps your version and writes the new one next to it as `<file>.epigram-new`.

**How to fix it.** Merge the changes from `<file>.epigram-new`, then delete it.

### F703

**Agent kit older than the installed epigram.** Default severity: warning.

**Why you see it.** `epigram agent status` found a kit written by an older epigram than the one installed.

**How to fix it.** Run `epigram agent update`.

## Security policy (F8xx)

### F801

**Route opts out of a policy with `unsafe_*`.** Default severity: warning.

**Why you see it.** An `unsafe_*` option is set to `True` on a route. There is one F801 per option, at the route's first decorator line, and epigram logs the same warning at startup. It covers:

- the options of `@chat`, `@generate`, `@embed` and `@predict`, including `unsafe_no_guard`, which turns the default guards off
- `@epigram.policy` on a plain handler, see [Policy opt-outs](decorators.md#policy-opt-outs)

**How to fix it.** Remove the opt-out, or keep it and accept that it shows in every check.

### F802

**Project rule disabled or changed in epigram.toml.** Default severity: warning.

**Why you see it.** An entry in `[check]` disables a code or changes its severity. There is one F802 per entry. F601 (a failing test) and F802 itself cannot be disabled or changed, and the message says so. See [epigram.toml](configuration.md#check).

**How to fix it.** Remove the entry from `[check]`, or keep it and accept that it shows in every check.

### F803

**Full prompt logging in a non-dev profile.** Default severity: warning.

**Why you see it.** `log_prompts = "full"` is set under `[storage]`, which applies to every profile, or under `[profile.<name>.storage]` for a profile other than `dev`.

**How to fix it.** Use `redacted` or `off` outside development.

### F804

**Cache shared across tenants.** Default severity: warning.

**Why you see it.** A route under `app/` has `@cache(..., per_tenant=False)`: one tenant's cached answer can be served to another. Reported by the `policy` stage of `epigram check`, and a ledger entry of kind `shared_cache`.

**How to fix it.** Remove `per_tenant=False`, unless the cached answers hold no tenant data.

### F805

**Text leaves the process.** Default severity: warning.

**Why you see it.** A setting sends text to another service:

| Setting | What is sent | Where it is reported |
|---|---|---|
| A hosted model as `[guard.classifier] model`, or as one of its fallbacks or its canary | The text it checks | `epigram check` (each such model), `epigram doctor` |
| `[observe.otlp] include_text = true` with an endpoint set | Prompt and output text | `epigram check` (stage `policy`), the log at server startup |
| An eval suite with `llm_judge` or `similarity` and a hosted `judge_model` or `similarity_model` | Every eval output, not redacted first | `epigram eval` |

The first two are also ledger entries of kind `text_export`. A media setting that sends bytes would trigger F805 too; no such setting exists yet (`log_media` is `"meta"` or `"off"`).

**How to fix it.** It depends on the setting:

- Classifier: use local or Python models only, when the text must stay in the process.
- OTLP: set `include_text = false` (the default).
- Evals: use a local judge or embedding model, or keep personal data out of eval cases.

### F806

**Default guard weakened in `[guard]`.** Default severity: warning.

**Why you see it.** A `[guard]` value turns off a default protection:

| Value | What it allows |
|---|---|
| `output_pii = "allow"` | Provider keys in model output |
| `output_pii = "mask"` or `"block"` with an `output_detectors` list without `"secret"` | Provider keys in model output |
| `images = "allow"` | An answer that loads an image from any site |
| `hidden_text = "allow"` | Hidden characters that reach the model |

Reported by the `policy` stage of `epigram check`. Each is also a warning in `epigram doctor` and an entry of kind `guard_weakened` in the [risk ledger](../guides/owned-code.md).

**How to fix it.** Keep the defaults, or accept that the warning shows in every check.

### F807

**Classifier guard fails open.** Default severity: warning.

**Why you see it.** `[guard.classifier] on_error = "allow"` is set. When the safety model fails or takes longer than `timeout_ms`, the text goes through unchecked.

**How to fix it.** Use `"block"`, the default, where moderation must hold. The client then gets 503 `guard_unavailable`.

### F808

**Guards in observe mode outside the dev profile.** Default severity: warning.

**Why you see it.** `[guard] mode = "observe"`, or `mode="observe"` on a guard decorator, is set in a profile other than `dev`. The guards record what they would block, and let it through. `epigram doctor` shows it too, and the [risk ledger](../guides/owned-code.md) records it as `guard_weakened`.

The `dev` profile does not report it, so run `epigram check --profile <name>` for each profile you deploy.

**Not reported.** A single check set to `"observe"`, such as `injection`: that is the default for some checks.

**How to fix it.** Go back to `"enforce"` once the false positives are handled.

## Data operations (F9xx)

### F901

**Tenant purge incomplete.** Default severity: error.

**Why you see it.** `epigram purge` could not rewrite a segment, or the tenant id is still found in a segment afterwards, for example in a corrupt segment ([F903](#f903)). The exit code is 1.

**How to fix it.** Fix the cause and run the purge again; a re-run is safe. See [Storage and Data](../architecture/storage-and-data.md#tenant-purge).

### F902

**Stored tenant key cannot be decrypted.** Default severity: error.

**Why you see it.** `epigram byok rewrap` reports it, and so does the server log for a request that needs the key. One of these is true:

- the master key that encrypted it is not in the keyring: neither `EPIGRAM_MASTER_KEY` nor `EPIGRAM_MASTER_KEY_PREVIOUS`
- authentication failed: the row was encrypted with a different master key, changed, or copied from another tenant or provider

`rewrap` is all or nothing, so nothing changes. The message names the tenant id, the provider and the master key id, never a key.

**How to fix it.** Put the old master key in `EPIGRAM_MASTER_KEY_PREVIOUS` and run `epigram byok rewrap`, or store the key again with `epigram byok set`. See [Tenant Keys (BYOK)](../guides/byok.md).

### F903

**Corrupt event segment skipped.** Default severity: warning.

**Why you see it.** `epigram purge` or a trace lookup (`epigram traces`, MCP `epigram_traces`) met a segment with a bad record followed by valid ones. Purge leaves the file unchanged.

**How to fix it.** A trace lookup needs no fix: it skips the bad record and goes on. After a purge, look for [F901](#f901) on the same segment. It means that the corrupt segment holds data of the tenant.

### F904

**Data directory in use by a running server.** Default severity: error.

**Why you see it.** Another process holds the data directory lock (`<data>/.lock`). The event log has one writer. The message names the holder's role and pid.

- `epigram purge` runs offline, so it refuses while a server holds the lock.
- A server does not start when another server or an `epigram console` uses the same data directory, or when a purge is running.
- `epigram console` does not start while a server uses the data directory.
- `epigram run --workers` above 1 is always refused.

**How to fix it.** Stop the other process or wait for the purge, or give each server its own data directory (`[storage] path`).

### F905

**Feedback refers to a request no longer in the event log.** Default severity: warning.

**Why you see it.** In [`epigram export feedback`](cli.md#epigram-export-feedback), the request was removed by retention or a purge, so its feedback row is left out of the export.

**How to fix it.** None needed. Export more often than the retention period if you need every row.

## Related

- [CLI](cli.md)
- [epigram.toml](configuration.md)
- [Errors and HTTP](errors-and-http.md)
