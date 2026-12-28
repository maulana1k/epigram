# Prompts, Evals and Feedback

How to version prompts, test changes with evals, and turn user feedback into datasets.

- A **prompt** is a versioned text file with placeholders.
- An **eval** runs that prompt on cases you wrote and scores the answers.
- **Feedback** is a score that your users send for an answer. It can become new eval cases.

The steps below take one prompt from the first version to a compared second version. They use the mock model, so they are free. You need a project from the `chat` template, see [Quickstart](../getting-started/quickstart.md).

## 1. Write the first prompt version

`epigram generate prompt support` writes `prompts/support.v1.md`. Change it to this:

```text
+++
description = "Support answers"
variables = ["product", "question"]
+++
You answer questions about {{ product }}. Be brief.
Question: {{ question }}
```

Edit a version only until the app has started with it. After that, make a new version.

## 2. Use it in a route

```python
# app/routes/chat/support.py
from epigram import Chat, Context, Message, chat, stream


@chat(model="fast", prompt="support@v1")
async def post(req: Chat, ctx: Context) -> stream[str]:
    text = ctx.prompt().render(product="Acme", question=req.last_user_text)
    question = Message(role="user", content=text)
    return ctx.model.stream([*req.messages[:-1], question], system="You are a support assistant.")
```

`prompt=` names the exact version. `ctx.prompt()` returns it, and `render()` fills in the values.

## 3. Write an eval suite

`epigram generate eval support` writes `evals/support.toml`. Replace its example with two cases:

```toml
# evals/support.toml
prompt = "support"
model = "fast"

[[cases]]
vars = { product = "Acme", question = "How long is the refund window?" }
expect = [{ scorer = "contains", value = "30 days", label = "refund_window" }]

[[cases]]
vars = { product = "Acme", question = "Say hello." }
expect = [{ scorer = "regex", value = "(?i)hello", label = "greeting" }]
```

## 4. Run the suite

Stop `epigram dev` first: an eval opens the same data directory, which has room for one process.

```bash
epigram eval support --model mock
```

```text
suite: support (prompt support, model mock)
candidate: support@v1   score: 0.500   n: 2 (2 samples)   stdev: 0.707   cost: 0.000000 USD
CHECK          SCORER    CANDIDATE  BASELINE
-------------  --------  ---------  --------
greeting       regex     1.000      -
refund_window  contains  0.000      -
result: no bar set (1 of 2 cases passed; set min_score in the suite, or compare with --baseline)
results: .epigram/evals/support-<time>.json
```

The mock model always answers "Hello from mock", so one of two cases passes. A case passes when it has the full score on every check. **No bar set** means that nothing says how good is good enough, so the run could not fail: the exit code is 0, and `result` in the JSON data is `pass`.

## 5. Make a second version and compare

```bash
epigram generate prompt support
```

This writes `prompts/support.v2.md`, a copy of the highest version. Replace "Be brief." with "Answer in one sentence." Then run both versions on the same cases:

```bash
epigram eval support --model mock --prompt support@v2 --baseline support@v1
```

```text
suite: support (prompt support, model mock)
candidate: support@v2   score: 0.500   n: 2 (2 samples)   stdev: 0.707   cost: 0.000000 USD
baseline:  support@v1   score: 0.500   n: 2 (2 samples)   stdev: 0.707   cost: 0.000000 USD
difference: +0.000   (noise: +/-0.000; inside the noise: not a real difference at this sample size)
margin: 0.02
CHECK          SCORER    CANDIDATE  BASELINE
-------------  --------  ---------  --------
greeting       regex     1.000      1.000
refund_window  contains  0.000      0.000
result: pass (1 of 2 cases passed)
results: .epigram/evals/support-<time>.json
```

The mock model gives the same text for every prompt, so there is no difference. To learn which prompt is better, run it on a real model: leave out `--model mock`. That can cost money.

## 6. Switch the route

Change `prompt="support@v1"` to `prompt="support@v2"` in the route. To go back, change it back.

## Version your prompts

A prompt is a file in `prompts/` named `<name>.<version>.md`, for example `support.v3.md`.

- The name uses lowercase letters, digits, `_` and `-` (at most 64 characters).
- The version is `v` and a whole number from 1, without leading zeros (`v1`, `v12`).

The file may open with TOML front matter between two `+++` lines:

| Key | Type | Default | Description |
|---|---|---|---|
| `description` | `str` | none | Free text for people and tools. |
| `variables` | list of `str` | none | The names the body uses. Required when the body has a placeholder. |
| `model` | `str` | none | Free text naming the model this prompt was written for. Epigram does not route by it. |

The body is the template. `{{ name }}` is replaced by a value. There is no other syntax: no logic, no includes. Write `{{{{` for a literal `{{`.

Every placeholder must be declared in `variables`, and every declared variable must be used. A bad file name, invalid front matter, or an undeclared or unused variable stops startup with [F210](../api-reference/diagnostics.md#f210).

### Use a prompt in a handler

Epigram never puts the prompt into the model call for you: the handler decides where the text goes.

| Call | Result |
|---|---|
| `ctx.prompt()` | The version named by the route's `prompt=` |
| `ctx.prompt("support", version="v3")` | Any prompt by name and version |
| `ctx.prompt("support")` | The highest version |

`render()` raises `ValueError` when a declared variable has no value or a value names an undeclared variable. Values are inserted as plain text and never rendered again.

The route reference must name an existing version, with the version written out. `support@latest`, a bare `support` or a missing version stops startup with [F408](../api-reference/diagnostics.md#f408), so evals and records always compare one exact version.

> **Warning:** Do not render input of the user into the system message. The model reads all of it as your instructions, so a user could replace them ([F515](../api-reference/diagnostics.md#f515)). Put the rendered text in a user message, in place of the last one, as in step 2.

A system text that changes with each request also keeps a prompt cache from matching. For a versioned system text, use a prompt that takes nothing from the request: `system=ctx.prompt("support-system", version="v1").text`.

### Versions are immutable

At startup epigram records each version in SQLite (table `prompt_versions`, unique on name and version) with the SHA-256 of the file. If a recorded file changes, startup stops with [F211](../api-reference/diagnostics.md#f211). In the dev profile it is a warning.

Make a new version for every change: copy `support.v3.md` to `support.v4.md` (`epigram generate prompt support` does this), edit the copy, and switch the route to `support@v4`.

| Command | What it shows |
|---|---|
| `epigram prompts list` | Every version and whether it is recorded |
| `epigram prompts show support@v3` | One version |
| `epigram prompts diff support@v3 support@v4` | The difference of two versions |

See [CLI](../api-reference/cli.md#epigram-prompts). Studio's **Prompts** page shows the same, with a diff view (see [epigram Studio](../studio/build.md#prompts)).

Each request on a route with `prompt=` records the reference in the event record field `prompt` (for example `"support@v3"`). The exact cache key includes the prompt version and its file hash. See [Caching](caching.md#the-key).

## Write an eval suite

An eval suite is a TOML file in `evals/`, named `<suite>.toml` (lowercase letters, digits, `_` and `-`, at most 64 characters). It has one target and a list of cases, each with checks that score the output from 0 to 1.

| Key | Type | Default | Description |
|---|---|---|---|
| `prompt` | `str` | none | Target a prompt by name. Each case's `vars` render the version under test, and the text goes to `model` as one user message. |
| `route` | `str` | none | Target a chat or generate route instead, for example `"/chat/support"`. Each case's `input` is sent to the route in-process through the full pipeline, guards included. |
| `model` | `str` | none | The model a prompt suite runs on, by its name in `epigram.toml`. `--model` overrides it. |
| `judge_model` | `str` | `""` | The model `llm_judge` asks. An empty string means not set. |
| `similarity_model` | `str` | `""` | The embedding model `similarity` uses. An empty string means not set. |
| `min_score` | `float` | none | Optional floor from 0 to 1: a candidate below it fails. |
| `cases` | tables or path | required | `[[cases]]` tables, or the path of a JSON-lines file under `evals/` with one case object per line, for example `cases = "evals/support.jsonl"`. |

Set exactly one of `prompt` and `route`. It decides what a case holds:

| Target | Key of a case | Content |
|---|---|---|
| `prompt` | `vars` | Exactly the variables of the prompt version |
| `route` | `input` | The user text, sent as one user message to a chat route or as `prompt` to a generate route |

Any problem in the file, or a target, model or prompt that does not exist, stops the run with [F213](../api-reference/diagnostics.md#f213) before any model is called.

### Checks

Every case has `expect`, a list of checks:

| Key | Type | Default | Description |
|---|---|---|---|
| `scorer` | `str` | required | One of the scorers below. |
| `value` | depends on the scorer | required | What the scorer checks against. |
| `weight` | number above 0 | `1` | A case score is the weighted mean of its checks. |
| `label` | `str` | none | Name of the check, at most 64 characters, for example `refund_window`. Results show a score per label. |

### Scorers

| Scorer | `value` | Scores 1 when |
|---|---|---|
| `exact` | text | The output equals the text, ignoring leading and trailing whitespace |
| `contains` | text | The output contains the text (case-sensitive) |
| `regex` | pattern | The pattern matches anywhere in the output (Python `re.search`) |
| `json_schema` | a JSON Schema table | The output is JSON valid for the schema |
| `similarity` | reference text | Not 0 or 1: the cosine similarity of the two embeddings, from 0 to 1 |
| `llm_judge` | a yes or no question | The judge model answers yes; no scores 0 |

`json_schema` supports these keywords. Any other is [F213](../api-reference/diagnostics.md#f213), never ignored:

- objects: `type`, `properties`, `required`, `additionalProperties`
- arrays: `items`, `minItems`, `maxItems`
- values: `enum`, `const`, `minLength`, `maxLength`, `minimum`, `maximum`
- combining: `anyOf`, and local `$ref` to `$defs`

### Judge one failure type per check

`llm_judge` asks one yes or no question per check, so each failure type gets its own score. Phrase the question so that yes is the good answer, and give it a `label`:

```toml
[[cases]]
vars = { product = "Acme", question = "Can I get my money back?" }
expect = [
  { scorer = "llm_judge", value = "Does the answer state the refund window?", label = "refund_window" },
  { scorer = "llm_judge", value = "Does the answer avoid promising a cash refund?", label = "no_cash_promise" },
]
```

The judge gets the question and the output, and must answer yes or no. Any other reply is a case error, never a silent 0.

- `llm_judge` calls a model, so it costs money and is not fully repeatable.
- With a hosted judge or embedding model every output leaves the process, unredacted ([F805](../api-reference/diagnostics.md#f805)).

## Run evals

```bash
epigram eval support --prompt support@v4 --baseline support@v3
```

| Side | Set with | Default |
|---|---|---|
| Candidate | `--prompt` | The highest version |
| Baseline | `--baseline`, run on the same cases and model | None |
| Baseline from a stored run | `--baseline-file` | None |

The gate fails ([F604](../api-reference/diagnostics.md#f604), exit code 1) when the candidate scores below the baseline minus the margin (`[eval] margin`, default `0.02`), or below `min_score`. Without a baseline only `min_score` applies, and without both the text output says `no bar set`.

Local models run with temperature 0 and a fixed seed, so a run repeats. `--repeats N` runs each case N times, and the case score is the mean.

> **Note:** `epigram eval` starts the app in its own process. Stop a server that uses the same data directory first, or the run ends with [F904](../api-reference/diagnostics.md#f904).

### Fail the build on a worse prompt

`epigram eval` is a CI gate: a worse prompt fails the build. Commit the result of the version in production, and CI runs only the candidate.

1. Run the suite on the version in production: `epigram eval support --prompt support@v3`.
2. Copy the results file it names to `evals/baseline/support.json` and commit it.
3. In CI, compare with that file:

```bash
epigram eval support --prompt support@v4 --baseline-file evals/baseline/support.json
```

New projects from the `chat` template hold `.github/workflows/eval.yml`. On each pull request it runs `epigram check --full --profile prod` as one job, and the evals as another. The eval job runs every suite in `evals/` against `evals/baseline/<suite>.json`. A suite without a committed baseline fails the step.

### Read the noise

With few cases, a small difference can be chance. The output helps you see that:

| Value | Meaning |
|---|---|
| `n` | Number of cases |
| `samples` | Number of scored outputs |
| `stdev`, and `stderr` in the results file | Spread of the case scores |
| `difference` | Candidate minus baseline |
| `noise` | Two standard errors of the per-case differences, about a 95% interval |

When the difference is inside the noise band, the output says so: do not claim a win or a loss from it. Add cases until the band is narrower than the difference you care about. The gate itself is unchanged: it still compares with the margin.

### Cost

A run stops before a call whose worst case (input estimate plus the output cap) would take the spend over `--max-cost-usd` (default `[eval] max_cost_usd`, `1.00` USD). Cases not run count as errors ([F605](../api-reference/diagnostics.md#f605), exit code 1). Case errors count as score 0 and are listed in the results file.

Eval traffic goes through the metered model layer:

- **A prompt suite** records each call in the event log as route `eval:<suite>` with the prompt version, with no API key.
- **A route suite** calls the route with a temporary API key of tenant `eval`, revoked when the run ends. Its requests use the limits and budget of the `default` limits profile and are recorded on the route itself. A request refused with 429 is retried after its `Retry-After`, at most three times.

`--model mock` is free and repeatable. It runs a prompt suite on the scripted mock model, and on a route suite turns every language model of the app into it, unless `epigram.toml` defines a model named `mock`. It answers the same text for every prompt, so it checks that a suite runs, not which prompt is better.

### Results file

Each run writes `<results_dir>/<suite>-<UTC time>.json` (`[eval] results_dir`, default `.epigram/evals`). `epigram eval --json` prints the same object without the model outputs. See [CLI](../api-reference/cli.md#epigram-eval) for the fields.

Model outputs in the file follow `[storage] log_prompts`: PII-redacted by default, raw with `"full"`, left out with `"off"`.

Studio's **Evals** page lists the stored runs with their scores and cases (see [epigram Studio](../studio/build.md#evals)). AI coding agents read them with the MCP tool `epigram_eval_results`, which never runs an eval (see [epigram mcp](../api-reference/mcp.md#tools)).

## Collect feedback

Every response carries a request id, in the `X-Request-Id` header and in the JSON body. Your client posts a score for it:

```bash
curl -X POST http://127.0.0.1:3000/feedback/<request-id> \
  -H "Authorization: Bearer $APP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"score": 1, "correction": "The refund window is 30 days."}'
```

```text
{"request_id":"<request-id>"}
```

The status is 202. Then look at the counts:

```bash
epigram feedback stats
```

```text
Feedback: 1 row(s)
  score -1: 0
  score  0: 0
  score  1: 1
  mean score: 1.000
  with correction: 1
```

Use `ctx.feedback_url` in a handler to give clients the right path.

| Field | Type | Default | Description |
|---|---|---|---|
| `score` | `int` | required | `-1`, `0` or `1`. |
| `label` | `str` | none | At most 64 characters, for example `wrong_tone`. |
| `correction` | `str` | none | The answer you wanted, at most 8 KiB of UTF-8. |

Any other body is 422 `invalid_request`. The request id in the path is 1 to 128 printable ASCII characters and is stored as sent. The endpoint uses the same API key auth as your routes (scope `api`) and the key's request rate limit; it charges no tokens or budget. `/feedback` is a reserved path: a route file there is refused at startup.

### How feedback is stored

- **One row per request id and tenant.** Posting again replaces it (last wins).
- **Joined later.** epigram does not look the request up when feedback arrives. The row belongs to the posting key's tenant, and the export joins it only with that tenant's requests, so feedback never attaches to another tenant's answer.
- **Personal data.** `label` and `correction` are written by users. epigram stores them like prompts in the event log, per `[storage] log_prompts`: PII-redacted by default, raw with `"full"`. With `"off"` no correction is stored, and the label is still stored, redacted.
- **Deletion.** `epigram purge` deletes a tenant's feedback.
- **Views.** `epigram feedback stats` and the MCP tool `epigram_feedback_stats` show counts and scores, never the text.

## Export datasets

```bash
epigram export feedback --format jsonl > feedback.jsonl
```

Each line is one feedback row joined with its request record: score, label, correction, route, model, prompt version, canary flag, and the stored input and output (redacted by default). Feedback on a request that retention or a purge removed from the event log is left out ([F905](../api-reference/diagnostics.md#f905)). See [CLI](../api-reference/cli.md#epigram-export-feedback).

Feedback can become a new eval set or a fine-tuning dataset for LoRA (planned, M7). See [Local Models](local-models.md#fine-tune-with-lora-m7).

> **Warning:** Corrections are written by users and may contain personal data. Review them before you use them as eval cases or training data.

## Limits and gotchas

- Evals test the cases you wrote. A passing suite is not proof of quality on real traffic.
- Models are not deterministic. Use a set margin and enough cases to avoid false failures, and read the noise band before you trust a difference.
- A [canary](models-and-fallback.md#canary) lets you test a new model on a share of traffic.
- Changing a route's prompt version changes its cache keys.
- Epigram does not stop you from deleting an old prompt file. Keep the versions that records, evals or other routes refer to.

## Related

- [CLI](../api-reference/cli.md)
- [Request Context](../api-reference/context.md)
- [Route Decorators](../api-reference/decorators.md)
- [Errors and HTTP](../api-reference/errors-and-http.md)
- [Storage and Data](../architecture/storage-and-data.md)
