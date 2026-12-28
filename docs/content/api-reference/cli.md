# CLI

The `epigram` command scaffolds projects, runs the dev and production servers, issues keys and inspects costs and logs.

## Commands

**Create a project and add files**

| Command | Use it to |
|---|---|
| [`epigram new`](#epigram-new) | Create a project |
| [`epigram generate`](#epigram-generate) | Add a route, job, service, guard, port, adapter, prompt or eval suite |
| [`epigram agent`](#epigram-agent) | Set up your AI coding agent for the project |

**Run and test**

| Command | Use it to |
|---|---|
| [`epigram dev`](#epigram-dev) | Run the app with hot reload |
| [`epigram console`](#epigram-console) | Try code at a Python prompt with your app running |
| [`epigram test`](#epigram-test) | Run the tests |
| [`epigram check`](#epigram-check) | Find problems in config, routes and code |
| [`epigram doctor`](#epigram-doctor) | Check models, keys and storage on this machine |

**Test prompts, models and guards**

| Command | Use it to |
|---|---|
| [`epigram eval`](#epigram-eval) | Score a prompt or route and compare it with a baseline |
| [`epigram prompts`](#epigram-prompts) | List, show and compare prompt versions |
| [`epigram guard test`](#epigram-guard-test) | See what a route's guards do with a text |
| [`epigram guard eval`](#epigram-guard-eval) | Measure guards on attacks and harmless texts |
| [`epigram pii scan`](#epigram-pii-scan) | Find personal data in files |

**Ship**

| Command | Use it to |
|---|---|
| [`epigram run`](#epigram-run) | Run the production server |
| [`epigram build`](#epigram-build) | Write a Dockerfile, and build an image |
| [`epigram deploy`](#epigram-deploy) | Put the app on your own server over SSH |

**Operate**

| Command | Use it to |
|---|---|
| [`epigram keys`](#epigram-keys) | Create, list and revoke API keys |
| [`epigram byok`](#epigram-byok) | Store tenants' own provider keys, encrypted |
| [`epigram jobs`](#epigram-jobs) | List, inspect and cancel background jobs |
| [`epigram purge`](#epigram-purge) | Delete a tenant's data |

**See what happened**

| Command | Use it to |
|---|---|
| [`epigram logs`](#epigram-logs) | Read recent requests |
| [`epigram traces`](#epigram-traces) | See where one request spent its time |
| [`epigram costs`](#epigram-costs) | See usage and cost by key, tenant, model or route |
| [`epigram canary status`](#epigram-canary-status) | Compare a model with its canary |
| [`epigram feedback stats`](#epigram-feedback-stats) | Count feedback and scores |
| [`epigram export feedback`](#epigram-export-feedback) | Export feedback with its requests |

**Look up**

| Command | Use it to |
|---|---|
| [`epigram routes`](#epigram-routes) | List the app's routes |
| [`epigram openapi`](#epigram-openapi) | Print the OpenAPI document |
| [`epigram api`](#epigram-api) | Get the exact signature of a public name |
| [`epigram docs`](#epigram-docs) | Search and read the docs offline |
| [`epigram schema`](#epigram-schema) | Print the JSON Schema of `epigram.toml` |
| [`epigram mcp`](#epigram-mcp) | Give an AI coding agent these lookups as tools |

`epigram --version` prints the version. `epigram <command> --help` lists the options of a command.

## Options for every command

These work before or after the command name:

| Option | Default | Description |
|---|---|---|
| `--root <dir>` | `.` | The project directory. |
| `--profile <name>` | per command | The config profile. `EPIGRAM_PROFILE` works too. |
| `--json` | off | Print the result as one JSON object, see [JSON output](#json-output). |

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | Runtime failure |
| `2` | Usage error or invalid configuration |

The entries below name the cases that are not obvious.

**Escaped characters.** Text for people is safe to show in a terminal. Characters in names, messages and stored text that a terminal would act on or not show are printed as escapes, for example `\x1b`. That includes a no-break space and the joiners inside some emoji. `--json` has the exact text. What your own code prints is not changed.

## JSON output

With `--json`, stdout carries exactly one JSON object and nothing else, so scripts and AI coding agents can parse the result:

```json
{"schema": "epigram.cli/1", "command": "keys list", "ok": true, "data": {"keys": []}, "diagnostics": []}
```

| Field | Description |
|---|---|
| `schema` | Envelope version, `epigram.cli/1`. |
| `command` | The command as typed, for example `doctor`, `keys create` or `generate route`. |
| `ok` | `true` when the command succeeded. |
| `data` | The command's result, listed as **JSON data** under each command below. When the command could not run it is `{"error": "<message>"}`. |
| `diagnostics` | Coded problems, each `{"code", "severity", "message", "file", "line", "hint", "docs"}`. See [Diagnostics](diagnostics.md). |

**Where it works.** Every command except `dev`, `run` and `mcp`. `console` takes it only with `-c` or piped code.

**Exit codes.** They do not change with `--json`.

**What goes to stderr.** Output that is not the result: pytest's output under `epigram test`, Docker's under `epigram build --image` and `epigram deploy`, and the `error:` line.

**Usage errors.** An unknown option, a missing argument or an unknown command prints usage text on stderr. The envelope on stdout has `ok: false` and the message in `data.error`, and the exit code is 2. `command` is the command name when epigram recognised one, otherwise empty.

## epigram new

Creates a project from a template.

```bash
epigram new my-ai-app --template chat
```

| Option | Default | Description |
|---|---|---|
| `<dir>` | required | Directory to create. It must be empty or absent, otherwise the command fails and changes nothing. |
| `--template` | `chat` | `chat`, `minimal` or `local`, see below. |
| `--agent` | ask or detect | The [agent kit](../guides/agent-kit.md) to write: `claude`, `grok`, `codex` or `none`. `cursor` is an alias of `grok`. |
| `--force` | off | Create the project even inside another epigram project. |

**Templates**

| Template | What you get |
|---|---|
| `chat` | A streaming `POST /chat` route on a mock model named `fast`, so it runs with no API keys |
| `minimal` | One plain `GET /` route and no model |
| `local` | Like `chat`, but `fast` is a local GGUF model at `models/model.gguf` |

- Every template includes `epigram.toml`, `app/routes/`, `app/services/`, `tests/` with a working example test, `.gitignore` and a `README.md`. See [Project Structure](../getting-started/project-structure.md).
- In `chat`, `epigram.toml` holds commented examples for OpenAI, Anthropic and a local model.
- For `local`, put the model file there yourself: epigram never downloads models. While it is missing, `epigram doctor` reports a clear error and the generated model test is skipped.

> **Planned:** A `rag` template arrives with RAG. See [Roadmap](../contributing/roadmap.md).

**Without `--agent`.** In a terminal, epigram asks. Otherwise it uses the coding agent that runs the command, or `none`. See [How epigram finds your agent](../guides/agent-kit.md#how-epigram-finds-your-agent).

**Inside another project.** When `<dir>` or any parent directory holds an `epigram.toml`, the command is refused with [F117](diagnostics.md#f117), exit code 2, and nothing is created. `--force` skips this check.

**JSON data.** `dir`, `template`, `agent` and `agent_source` (`flag`, `asked`, `running` or `default`).

## epigram generate

Adds a file from a template. An existing file is never overwritten.

```bash
epigram generate route chat/support
epigram generate route "orders/[order_id]" --kind plain
epigram generate predict classify --model clf
epigram generate job embed-docs
epigram generate tool find-order
```

| Command | Writes |
|---|---|
| [`route <path>`](#generate-route) | A chat or plain route |
| [`predict <path>`](#generate-predict) | A typed route over a model that is not a language model |
| [`job <name>`](#generate-job) | A background job |
| [`tool <name>`](#generate-tool) | A tool a model may call |
| [`service <Name>`](#generate-service) | A service class |
| [`guard <name>`](#generate-guard) | A custom guard |
| [`port <name>`](#generate-port) | A port with a fake adapter |
| [`adapter <port> <name>`](#generate-adapter) | An adapter for a port |
| [`prompt <name>`](#generate-prompt) | The next version of a prompt |
| [`eval <suite>`](#generate-eval) | An eval suite with one example case |

Every kind takes `--dry-run`: it prints the files and writes nothing.

**Exit codes.** `1` when the file already exists, `2` for an invalid name.

**JSON data.** Every kind has these fields. The sections below list the others.

| Field | Description |
|---|---|
| `file` | The new file, relative to the project. |
| `files` | Every new file, each with `path` and `content`. |
| `dry_run` | `true` when nothing was written. |

### generate route

Writes `app/routes/<path>.py`. A `[name]` segment becomes a path parameter argument.

```bash
epigram generate route "orders/[order_id]" --kind plain
```

| Option | Default | Description |
|---|---|---|
| `--kind` | `chat` | `chat` is a streaming `@chat` route on the first model in `epigram.toml`. `plain` is a `get` route. |

**JSON data.** Also `method`, `path` and `kind`.

### generate predict

Writes `app/routes/<path>.py` with a typed `@predict` route.

```bash
epigram generate predict classify --model clf
```

| Option | Default | Description |
|---|---|---|
| `--model` | the first onnx, python or `protocol = "http"` model | The model of the route. A language model is refused ([F404](diagnostics.md#f404)). |

- For an ONNX model, the input and output fields, tensor names and dtypes come from the model. It is loaded briefly to read them, which needs `epigram[onnx]`.
- For python and hosted models, the fields are placeholders to replace.

See [Any Model](../guides/any-model.md).

**JSON data.** Also `method`, `path`, `kind`, `model` and `model_kind`.

### generate job

Writes `app/jobs/<name>.py` with a typed payload model, `@job("<name>", concurrency=1, retries=2)` and a handler that loops over `job.chunks`.

```bash
epigram generate job embed-docs
```

The name is 1 to 64 letters, digits, `-` and `_`, starting with a letter. Dashes become underscores in the file name. A name already used by a job file is refused. See [Jobs and Batch](../guides/jobs-and-batch.md).

**JSON data.** Also `job` (the job name), `method`, `path` (`/jobs/<name>`) and `kind`.

### generate tool

Writes `app/tools/<name>.py` with one `@tool` function. Replace its docstring, which the model reads, its parameters and its body.

```bash
epigram generate tool find-order
```

The file starts with `writes=True`, the safe choice: it marks a tool that changes data. Set `writes=False` when the tool only reads.

The name is 1 to 64 letters, digits, `-` and `_`, starting with a letter, and not a Python keyword. Dashes become underscores. A name already used by a tool file is refused. `epigram check` reports a problem in a tool file as [F215](diagnostics.md#f215). See [Tools and Agents](../guides/tools-and-agents.md).

**JSON data.** Also `function`.

### generate service

Writes `app/services/<snake_name>.py` with a `@service` class.

```bash
epigram generate service KnowledgeBase
```

**JSON data.** Also `class`.

### generate guard

Writes `app/guards/<name>.py` with one custom guard, `async def <name>(text, ctx) -> GuardResult`. It passes every text until you write the check.

```bash
epigram generate guard no-competitors
```

The name is 1 to 64 letters, digits, `-` and `_`, starting with a letter, and not a Python keyword. Dashes become underscores. See [Guardrails](../guides/guardrails.md).

**JSON data.** Also `function`.

### generate port

Writes a port and a fake adapter for it, and selects the fake in `epigram.toml`.

```bash
epigram generate port payments
```

It writes three things:

- the Protocol `app/ports/<name>.py`
- an in-memory fake adapter `app/adapters/<name>/fake.py`
- `<name> = "fake"` under `[adapters]` in `epigram.toml`. The table is added when missing.

The name is lowercase letters, digits and `_`, starting with a letter, and not a Python keyword. A port that `epigram.toml` already sets is refused. See [Hexagonal Layout](../guides/architecture-hexagonal.md).

**JSON data.** Also `port`, `class`, `adapter_file` and `config` (`file`, `table`, `key`, `value`).

### generate adapter

Writes `app/adapters/<port>/<name>.py` with a `@service` class, for example `StripePayments`, that holds a stub for every method of the port's Protocol.

```bash
epigram generate adapter payments stripe
```

The port must exist. `epigram.toml` is not changed: pick the adapter with `[adapters] <port> = "<name>"`.

**JSON data.** Also `port`, `adapter` and `class`.

### generate prompt

Writes the next version, `prompts/<name>.v<N>.md`: a copy of the highest version, or a starting template for a new prompt.

```bash
epigram generate prompt support
```

The name is 1 to 64 characters of `[a-z0-9_-]`. An existing version is never changed. Edit the file before the app records it at startup ([F211](diagnostics.md#f211)).

**JSON data.** Also `name`, `version`, `ref` and `copied_from`.

### generate eval

Writes `evals/<suite>.toml` with one example case to replace.

```bash
epigram generate eval support
```

It targets the first of these that exists:

1. The prompt named like the suite, with its variables and the first language model.
2. The chat or generate route in `app/routes/<suite>.py`.

With neither, it exits with code 2. See [Prompts, Evals and Feedback](../guides/prompts-evals-feedback.md#write-an-eval-suite).

**JSON data.** Also `suite` and `target`.

## epigram agent

Writes, refreshes or lists the agent kit files, and prints the project state for an agent.

```bash
epigram agent init                  # detects the agent, or give --agent claude, grok or codex
epigram agent update
epigram agent status
epigram agent brief
```

| Subcommand | Description |
|---|---|
| `init [--agent NAME]` | Add the kit of an agent: `claude`, `grok` or `codex`. `cursor` is an alias of `grok`. |
| `update` | Refresh the kit from the installed epigram. It never overwrites a file you edited: it writes `<file>.epigram-new` and reports [F702](diagnostics.md#f702). |
| `status` | List the files. Reports F702 for edited files and [F703](diagnostics.md#f703) for a kit older than the installed epigram. |
| `brief` | Print check errors, models, jobs, routes, skills and the state of the kit, for the start of an agent session. |
| `brief --hook` | The same as a session start hook, see below. |

The kit is `AGENTS.md`, and the rules, skills, helper agents, hooks and MCP setup of each agent, tracked in `.epigram/agent.lock`. See [Agent kit](../guides/agent-kit.md).

**`init` without `--agent`.** It uses the agent that runs the command, else the only one set up in the project, else the only one installed. With none or several it exits with code 2.

**`brief`.** It exits with code 0 also when the check finds errors.

**`brief --hook`.** It reads a session start payload from stdin, finds the project like [`epigram check --hook`](#epigram-check), and always exits with code 0. Grok Build gets a JSON object with `additional_context`, Claude Code and Codex get plain text.

**JSON data of `init` and `update`.** `epigram` (the version), `agents`, `files` (each with `path`, `kind` and `action`) and `epigram_new` (the files written next to edited ones). `init` adds `agent` and `agent_source` (`flag`, `running`, `project` or `installed`).

**JSON data of `status`.** `epigram` (the version that wrote the kit), `installed`, `agents` and `files` (each with `path`, `kind` and `state`).

**JSON data of `brief`**

| Field | Description |
|---|---|
| `epigram`, `project` | The epigram version and the project name. |
| `counts`, `errors` | What the check found. |
| `routes`, `jobs` | `null` when an error keeps epigram from reading them. |
| `models` | The models. |
| `kit` | `agents`, `outdated`, `edited`, `missing` and `damaged`. |
| `skills` | The skills. |

## epigram dev

Runs the server with hot reload and the `dev` profile.

```bash
epigram dev
```

| Option | Default | Description |
|---|---|---|
| `--host` | `[server].host` | Address to listen on. |
| `--port` | `[server].port` | Port. The templates set 3000 for `dev`; without a setting it is 8000. |
| `--profile` | `dev` | Another config profile. |

**Dev key.** The `dev` profile creates a dev admin key on first start and prints it once.

**Reload.** It reloads when a Python file under `app/`, a file under `prompts/` or `epigram.toml` is added, changed or deleted. Restart it after you change `[server]` settings or environment variables.

**Studio.** It also serves [epigram Studio](../studio/introduction.md) at `/_epigram`.

## epigram console

Starts the app in this process and opens a Python prompt with top-level `await`. For a first session, see [Try a model in the console](../guides/models-and-fallback.md#try-a-model-in-the-console).

```bash
epigram console
epigram console -c '(await client.get("/healthz")).json()'
epigram console < script.py
```

| Option | Default | Description |
|---|---|---|
| `-c CODE` | none | Run `CODE` and exit, without a prompt. Code piped to stdin works the same way. |
| `--no-history` | off | Do not read or write the history file. |
| `--profile` | `dev` | Another config profile. |

**Names at the prompt**

| Name | Description |
|---|---|
| `app` | The running `Epigram` app. |
| `config` | The loaded settings (`app.config`). |
| `models` | `models["<name>"]` has the calls of `ctx.models` in a handler: `complete`, `stream`, `embed` and `predict`. |
| `services` | Your running singleton services by class name, chosen adapters included: `services["KnowledgeBase"]`. A request-scoped service has no running instance: call its route with `client`. |
| `prompts` | The prompt versions of `prompts/`: `prompts.get("support")`. |
| `client` | An `httpx.AsyncClient` that calls the app in-process and sends an API key. |
| `ctx` | A [request context](context.md) with the console's key and tenant. `ctx.model` is `None`, because there is no route. |
| `reload()` | Load `app/` and `epigram.toml` again. |
| `Message` | `epigram.Message`, which every chat call needs. |

**Model calls.** Each call on `models` is treated as one request: API key, input caps, rate limits, the `[guard]` defaults, budget, timeout, cost and one event record. The record and the usage have the route `console`. The guards of a route's own decorators run when you call that route with `client`.

**The console's key.** In the dev profile it is the dev admin key, so the console shares its budget. In other profiles it is an `api` key of the tenant `epigram-console`. The key's id stays the same, so budgets add up over sessions. Its secret is new in every session and is never written down.

**Reload.** `reload()` runs when the line has finished; in a script, use `await reload()`.

- Your variables stay, and the console names those that still hold old code.
- If the new code or config does not load, the app from before the change keeps running.
- Only `app/` and `epigram.toml` are loaded again. After a change to other modules, restart the console.
- A reload stops and starts the app, so rate limit counters start again and local models load again.

**Errors and keys.** An error prints a traceback and the prompt returns. Ctrl-C stops the running call. Ctrl-D, `exit()`, SIGTERM and SIGHUP leave and shut the app down. Tab completes names. While the prompt waits, background tasks and queued jobs run.

**History.** Prompt lines are saved in `.epigram/console_history` with mode 0600, at most 1000 when a session starts. A statement is not saved when it holds a provider key, a known secret, personal data, or a quoted value for a name such as `password`, `token` or `api_key`. This is a filter for known forms, not a guarantee: use `--no-history` for sensitive work.

**Secrets.** Secrets in what the console writes to stdout and stderr are shown as `<SECRET>`:

- the values of the key variables your config names
- environment variables and `[app]` settings with a secret-sounding name
- provider keys, epigram keys and passwords in URLs

Values shorter than 6 characters are not masked. A secret that your code changes first (encodes, splits or cuts) is not found.

**Production.** Production needs `--profile prod`. `EPIGRAM_PROFILE=prod` alone is refused with exit code 2, so that a variable left in a shell does not open production by accident. A profile named `production` is treated the same way. The console prints a warning first. Queued production jobs run while it is open.

> **Note:** A console and a server cannot share a data directory, because the event log has one writer. While `epigram dev` or `epigram run` uses it, the console does not start ([F904](diagnostics.md#f904)), and the other way round. Stop the server, or give the console its own data directory: `EPIGRAM__STORAGE__PATH=.epigram/console-data epigram console`. It then has its own keys, records and budgets, so what it spends does not count against the server's budgets.

**Exit codes** with `-c` or piped code:

| Code | Meaning |
|---|---|
| `0` | The code ran. The value of a final expression is printed, as at the prompt |
| `1` | The code raised an error, or the console could not start |
| `2` | A usage or config error |
| `130` | Ctrl-C |
| other | The code of `sys.exit()` |

**JSON data** (`-c` or piped code only; `--json` at the prompt is refused with exit code 2)

| Field | Description |
|---|---|
| `exit_code` | As above. |
| `output` | What the code printed. |
| `result` | The repr of a final expression, or `null`. Only when the code ran. |
| `error` | The last line of the traceback, which goes to stderr. Only when the code failed. |

## epigram test

Runs pytest in the project with the `epigram.testing` fixtures loaded.

```bash
epigram test
epigram test -v
epigram test -k chat -x
```

Every argument goes to pytest unchanged, except `--root`, `--profile`, `--json` and `-h`/`--help`. Everything after `--` goes to pytest too.

**Fixtures**

| Fixture | Description |
|---|---|
| `epigram_app` | The started app, with the `test` profile and a temporary data directory. |
| `client` | An httpx client with an admin key. |
| `mock_model(name, script)` | Scripts a model's reply. |

Tests are async functions marked with `pytest.mark.anyio`. The generated `tests/test_chat.py` shows how.

A model with a [canary](../guides/models-and-fallback.md) gets the same script on its canary, so the test does not depend on which arm its tenant falls on. Mock the canary by its own name to script it differently.

**No accidental cost.** A model call to a hosted provider (any host that is not a loopback address) fails with [F606](diagnostics.md#f606) before a request is sent. It is a 503 `upstream_unavailable` with the code in the message, and no fallback model is tried. Local models and servers on `localhost` are not blocked. You have two choices:

- Mock the model with `mock_model`.
- Mark the test `@pytest.mark.allow_hosted` to make real calls. `running_app(root, allow_hosted=True)` does the same outside pytest.

**Refused options.** epigram refuses pytest options that load code or reach outside the project, and names the option. The exit code is 2. Run pytest directly if you need them.

- `-p`, `-c`/`--config-file`, `-o`/`--override-ini`
- `--basetemp`, `--rootdir`, `--confcutdir`, `--pyargs`
- test paths outside the project

**Exit codes.** pytest's own exit code is returned.

**JSON data.** `exit_code` and `pytest_args`. pytest's output goes to stderr.

## epigram check

Checks the project without starting a server or loading a model, and reports every problem as a [diagnostic](diagnostics.md).

```bash
epigram check
epigram check app/routes/chat.py
epigram check --full
epigram check --owned
```

| Option | Default | Description |
|---|---|---|
| `PATHS` | the project | Files or directories that limit the `api` and `rules` stages. `config` and `discovery` always cover the whole project. |
| `--full` | off | Also run the stages for models, evals, types and tests. |
| `--owned` | off | Print the risk ledger of owned customizations instead of the problems. |
| `--hook` | none | `pre`, `post` or `stop`: run as a hook of a coding agent, see below. |

**Stages**

| Stage | Codes | Finds |
|---|---|---|
| `config` | F1xx | Every problem in `epigram.toml`, not only the first |
| `discovery` | F2xx, F3xx | Routes and services that would not start |
| `api` | F4xx | Unknown `epigram` names, decorator options, model names and kinds |
| `rules` | F5xx | Broken project rules |
| `policy` | F7xx, F8xx | Security policy and owned code |

**Stages with `--full`**

| Stage | Codes | Finds |
|---|---|---|
| `models` | F209 | `@predict` handlers that do not match the tensor names of their ONNX models |
| `evals` | F210, F213, F605 | Suites under `evals/` that do not work |
| `types` | F602, F603 | Type errors, from pyright (on `PATH`) or mypy (importable) |
| `tests` | F601 | Failing tests, run like `epigram test` |

- `models` loads the models with the embedded engine. It is `skipped` when no model loads.
- `evals` reports F213 for a suite that does not parse or names an unknown prompt, route or model, and F210 for a bad prompt file. With `[check] eval = true` it also reports F605 for cases that end in an error on the mock model.
- `types` reports F603 when neither checker is installed.

**Exit codes.** `1` when any diagnostic has severity `error`, otherwise `0`. Warnings and info do not fail the check.

**JSON data.** `stages`, each `{"name", "status", "duration_ms"}` with the status `ok`, `failed` or `skipped`, and `counts` (`error`, `warning`, `info`). The envelope's `diagnostics` holds every problem found. With `--owned`, `data` is `{"ledger": [...]}`.

**Hooks.** The [agent kit](../guides/agent-kit.md) sets these up. Each reads the hook's JSON from stdin.

| Hook | Description |
|---|---|
| `--hook post` | For a `PostToolUse` hook of Claude Code or Codex. Checks the edited files, prints diagnostics to stderr and exits 2 when there are errors, so the agent sees them. |
| `--hook stop` | For a `Stop` hook. Runs `--full` and exits 2 with the diagnostics when there are errors. |
| `--hook pre` | Reserved. Behaves like `--hook post` without a file. |

- **Edited files.** `post` takes `tool_input.file_path`, or every file named in an `apply_patch` text. A deleted file or an `epigram.toml` edit checks the whole project. Other files, and files outside the project, are ignored.
- **No loop.** When the JSON has `"stop_hook_active": true`, `stop` prints a one-line report and exits 0, so the agent is never stuck.
- **Grok Build.** Its hooks always exit 0. After an edit, the diagnostics are on stderr. At a stop, errors are one `followup_message` in a JSON object on stdout.
- **Project.** epigram tries `--root`, the payload's `cwd`, `$CLAUDE_PROJECT_DIR`, then the working directory. Each is walked up to the nearest `epigram.toml`.
- **Other problems.** No project, an unknown option or another usage error prints a note on stderr and exits 0. Only real check errors exit 2.

See [epigram check](../guides/epigram-check.md).

## epigram doctor

Prints the configuration, the routes and the services, and checks each model and the storage on this machine.

```bash
epigram doctor
```

It prints the configuration summary, the route table (method, path, kind, model and file) and the services. An `api_key_env` is shown as set or not set, never its value. Then it checks:

| Check | Problem |
|---|---|
| Hosted models | The provider's key environment variable is not set, or an `openai` or `anthropic` model has no `[providers.<name>]` table. epigram does not call the provider |
| Local models | The file is missing, is not a GGUF file, or the engine cannot load it |
| Tenant keys | The master key does not load ([F108](diagnostics.md#f108)), or `epigram[byok]` is not installed ([F113](diagnostics.md#f113)) |
| ONNX models | `onnx_library` does not exist, or ONNX Runtime does not import ([F113](diagnostics.md#f113)) |
| Guards | A default is weakened (warning) |
| Packages | `requirements.txt` cannot be used in an image, or a package is not installed here (warning) |
| Storage | The data directory is not writable, or the metadata database does not open |
| OTLP export | The endpoint does not answer `2xx` (warning) |

**Local models.** The report shows the loaded model's name, `n_ctx_train`, `n_vocab`, `n_embd` and whether it is an embedding model, or the reason the load failed. llama.cpp's build and CPU/GPU feature line follows.

**Tenant keys.** Checked for a model with `key_source` other than `"env"`. The master key is read from `[byok] master_key_env`. The report shows how many keys are in the keyring, never a key.

**Guards.** For each `@chat`, `@generate` and `@predict` route, the report shows what runs on input and output after the `[guard]` defaults are applied:

- mode, PII action and detectors, hidden text, `max_chars`, blocklist source and phrase count, injection rules
- images, links, `link_hosts`, `leak`, `moderation`, schema, `on_fail`, custom guard names

It also shows what `ctx.untrusted` does with flagged text, and the classifier. Blocklist phrases are never printed. These are warnings: a route with `unsafe_no_guard=True`, a `[guard]` value or decorator option weaker than the default, observe mode in a profile other than `dev`, and a hosted classifier.

**Packages.** Checked when the project has a `requirements.txt`: lines that `epigram build` refuses, and listed packages that are not installed here. A project with packages in `pyproject.toml` or a `uv.lock` only gets the command that writes the file.

**OTLP export.** Checked when `[observe.otlp] endpoint` is set. An empty export (no spans, no text) is posted to `<endpoint>/v1/traces` with the headers from `headers_env`, with a 3 second timeout. A failure is only a warning, because export failures never change responses.

**Exit codes.** `1` when any check fails, `2` when `epigram.toml` is invalid. Warnings do not count.

**JSON data**

| Field | Description |
|---|---|
| `profile`, `storage` | The profile and the data directory. |
| `providers` | Each with `key_set`, never the value. |
| `models`, `routes`, `services` | What the project has. |
| `guards` | `defaults`, `routes` and `classifier` (`model`, `format`, `on_error`, `hosted`, or `null`). Only when a route can be guarded. |
| `requirements` | As in the [build manifest](#epigram-build), or `null`. |
| `checks` | Each has `status` (`ok`, `warn` or `fail`) and `message`. |
| `failures` | How many checks failed. |
| `otlp` | `url` and `status`. Only when the endpoint of an OTLP export answered. |

A missing provider key is also reported as diagnostic [F106](diagnostics.md#f106). A route or service problem that stops the app from building carries its F2xx or F3xx code.

## epigram eval

Runs the eval suite `evals/<suite>.toml` and compares the candidate with a baseline.

```bash
epigram eval support --prompt support@v4 --baseline support@v3
epigram eval support --prompt support@v4 --baseline-file evals/baseline/support.json
epigram eval support --model mock --json
```

| Option | Default | Description |
|---|---|---|
| `<suite>` | required | The suite name. |
| `--model M` | the suite's `model` | Model a prompt suite runs on. `mock` is the scripted mock model, unless `epigram.toml` defines a model named `mock`. A route suite accepts only `mock`. |
| `--prompt name@vN` | the highest version | Candidate prompt version. Prompt suites only. |
| `--baseline name@vN` | none | Baseline prompt version, run on the same cases and model. Prompt suites only. |
| `--baseline-file F` | none | Compare with a stored results file of the same suite instead of running a baseline. Not together with `--baseline`. |
| `--margin X` | `[eval] margin` | How far below the baseline the candidate may score, from 0 to 1. |
| `--repeats N` | `1` | Runs per case, at least 1. The case score is the mean. |
| `--max-cost-usd X` | `[eval] max_cost_usd` | Stop the run before it could spend more. |

It starts the app in-process (models, prompts and routes) and stops it when done, so it needs no running server. Stop `epigram dev` first: while a server uses the same data folder, `epigram eval` fails with [F904](diagnostics.md#f904). To run a suite while `epigram dev` runs, use the [Evals page of Studio](../studio/build.md#evals). See [Prompts, Evals and Feedback](../guides/prompts-evals-feedback.md#write-an-eval-suite) for the suite format.

> **Note:** Model calls cost money unless the models are local or mock.

**Exit codes**

| Code | Meaning |
|---|---|
| `0` | Pass. Also when the suite has no `min_score` and there is no baseline: the text output then says `no bar set`, because nothing could fail |
| `1` | The gate failed ([F604](diagnostics.md#f604)) or the run is incomplete ([F605](diagnostics.md#f605)) |
| `2` | A usage error, or a problem in the suite ([F213](diagnostics.md#f213)) |

**JSON data.** The results file without model outputs:

| Field | Description |
|---|---|
| `version` | Results file format, `1`. |
| `suite`, `target` | Suite name; `{"prompt": "<name>"}` or `{"route": "<path>"}`. |
| `created_at` | UTC start time, ISO 8601. |
| `candidate`, `baseline` | One run each, see below. `baseline` is `null` without one. |
| `baseline_source` | `"run"`, the `--baseline-file` path, or `null`. |
| `margin`, `min_score`, `max_cost_usd` | The values the gate and the cap used. |
| `cost_usd` | Spend of this run. A stored baseline adds nothing. |
| `comparison` | `null` without a baseline, else see below. |
| `result` | `"pass"` or `"fail"`. |
| `results_file` | Path of the results file, relative to the project root. |

**Fields of `candidate` and `baseline`**

| Field | Description |
|---|---|
| `ref`, `model` | `support@v4`, or the route path; and the model. |
| `score` | The score of the run. |
| `n`, `samples`, `repeats` | Cases, scored outputs and runs per case. |
| `stdev`, `stderr` | Of the case scores. `null` below 2 cases. |
| `errors`, `complete`, `stopped_at_cap` | Whether every case was scored, and why not. |
| `cost_usd` | Cost of this side. |
| `checks` | Per label, else scorer: `check`, `scorer`, `n` and `mean`. |
| `cases` | One object per case, see below. |

**Fields of a case**

| Field | Description |
|---|---|
| `index` | From 0. |
| `score`, `scores` | The case score, and one score per repeat. |
| `checks` | Each `label`, `scorer`, `weight` and `score`. |
| `error` | `null` or the first error. |
| `cost_usd` | Cost of the case. |
| `outputs` | Only in the results file: one per repeat, stored as `[storage] log_prompts` says. |

**Fields of `comparison`**

| Field | Description |
|---|---|
| `difference` | Candidate minus baseline. |
| `paired` | Whether both sides have the same cases. |
| `noise` | Two standard errors, `null` below 2 cases. |
| `within_noise` | Whether the difference is inside the noise. |

## epigram prompts

Reads the prompt files in `prompts/` and changes nothing.

```bash
epigram prompts list
epigram prompts show support@v3
epigram prompts diff support@v3 support@v4
```

| Subcommand | Description |
|---|---|
| `list` | One row per version: reference, variables, record status, the start of the SHA-256 and the description. |
| `show <name>[@<version>]` | The version's file, record status, description, model, variables and SHA-256, then its body. A bare name shows the highest version. |
| `diff <old> <new>` | A unified diff of the two versions' whole files, front matter included. Both arguments are `name@version`. |

See [Prompts, Evals and Feedback](../guides/prompts-evals-feedback.md#version-your-prompts).

**Record status.** It compares the file with the version recorded in SQLite at startup. The database is opened read-only and never created.

| Status | Meaning |
|---|---|
| `recorded` | Same SHA-256 |
| `not_recorded` | The app has not started since the file was added |
| `changed` | The file differs from the record ([F211](diagnostics.md#f211)). Restore it and make a new version |

**Trust.** Prompt files are written by the project, so their text is not marked untrusted like request text.

**Exit codes.** `1` for a broken prompt file ([F210](diagnostics.md#f210)), as at startup. `2` for an unknown name or version.

**JSON data of `list`.** `prompts`, one object per version: `ref`, `name`, `version`, `description`, `model`, `variables`, `sha256`, `file`, `status` and `recorded_at` (`null` when not recorded).

**JSON data of `show`.** The same object plus `text`, the body without front matter.

**JSON data of `diff`**

| Field | Description |
|---|---|
| `old`, `new` | The two references. |
| `same` | `true` when the files are equal. |
| `diff` | Unified diff text, empty when `same`. |
| `variables_added`, `variables_removed` | Variables that only one version has. |

## epigram guard test

Runs a route's [guards](../guides/guardrails.md#test-a-guard) on a file or stdin, with the same code the request pipeline uses.

```bash
echo "mail me at someone@example.com" | epigram guard test --route /chat
epigram guard test --route /chat --side output answer.txt
epigram guard test --side untrusted page.txt
epigram guard test notes.txt --json       # the [guard] defaults
```

| Option | Default | Description |
|---|---|---|
| `FILE` | stdin | The text to check, as one message. `-` also means stdin. |
| `--route` | the `[guard]` defaults | Path of a `@chat`, `@generate` or `@predict` route. The defaults are those of a route with no guard decorator. |
| `--side` | `input` | `input`, `output` or `untrusted`. The last is what `ctx.untrusted` does with the text as one item. |
| `--classifier` | off | Also call the `[guard.classifier]` model. It can cost money when the model is hosted. |

No server is started, and no model is called without `--classifier`. Custom guards are your own code and really run. One that uses `ctx.models` fails here, and a schema's `retry` or `fallback` is not run.

**What it prints**

- the mode, the action and what blocked
- what each check did, with rule ids, scores and counts
- the findings, as kinds and offsets
- what each custom guard did, the schema result and the masked text
- the checks that are left out: moderation without `--classifier`, and the leak check, which needs the system prompt of a real request

The action is `pass`, `mask`, `replace`, `strip`, `would_block`, `block` or `error`. `would_block` means that the check only observes: a request goes through.

**What it never prints.** A matched value. Blocked text is not printed at all, and blocklist phrases and custom guard reasons are left out. Personal data that the route's guards let through is still masked in the printed text (counted as `display_redacted`).

**Exit codes**

| Code | Meaning |
|---|---|
| `0` | The guards ran. A block is a successful test |
| `1` | A guard failed. A request would get `500 internal`, or `503 guard_unavailable` for the classifier |
| `2` | An unknown or unguarded route, bad guard options, `--classifier` without a `[guard.classifier]`, or a refused file |

### Files it refuses to read

`epigram guard test`, `epigram guard eval` and `epigram pii scan` refuse files that hold keys and passwords no detector masks, even through a link:

- environment files: `.env`, `.env.local` and other names starting with `.env`. A `.env` that is itself a link to a file with another name is refused too. That other file is an ordinary file under its own name.
- anything in the data directory of the selected profile (`--profile`, then `EPIGRAM_PROFILE`)

If `epigram.toml` cannot be loaded, the data directory is unknown and every file is refused; stdin still works for `epigram pii scan`. The MCP tools [`epigram_guard_test`](mcp.md#epigramguardtest) and [`epigram_pii_scan`](mcp.md#epigrampiiscan) refuse the same files, with the MCP server's profile.

### JSON data of guard test

| Field | Description |
|---|---|
| `route` | The route, or `null`. |
| `side`, `mode` | The side, and `enforce` or `observe`. |
| `action` | As above. |
| `blocked_by` | `max_chars`, `blocklist`, `pii`, `injection`, `custom`, `moderation`, `untrusted`, `images`, `links`, `schema` or `null`. |
| `checks` | The entries of the audit record: `check`, `mode`, `action`, and `rules`, `score`, `version`, `ms` and `counts` where they apply. |
| `not_run` | Names of checks that were left out. |
| `findings` | Each `kind`, `start`, `end`, `line`, `column` and `action`. Blocklist and personal data only. |
| `counts` | Findings by kind. |
| `custom` | Each `guard` and `action`: `ok`, `replace`, `block`, `would_block`, `error` or `not_run`. |
| `schema`, `schema_error` | The schema result. |
| `unsafe_no_guard` | Whether the route turns the default guards off. |
| `text`, `display_redacted` | The masked text, and what was masked only for display. |
| `error` | Why a guard failed, or `null`. |

## epigram guard eval

Runs a route's guards, in process, on labelled attacks and harmless texts. It reports what was caught and what was flagged by mistake.

```bash
epigram guard eval --route /chat                               # built-in pack, no model, no cost
epigram guard eval --route /chat --min-catch 0.2 --max-fp 0.02
epigram guard eval --route /chat --cases evals/guard/mine.jsonl --max-fp 0.02
epigram guard eval --route /chat --baseline-file evals/baseline/guard.json
```

> **Note:** The built-in pack finds regressions. It is public and its texts are fixed, so it does not predict real attacks, and a high catch rate does not mean that an app is safe from prompt injection. No guard stops prompt injection.

| Option | Default | Description |
|---|---|---|
| `--route R` | the `[guard]` defaults | Route path. |
| `--cases FILE` | the built-in pack | A case file to run instead of the pack. Repeatable. |
| `--min-catch X` | no limit | Fail when a smaller share of the attacks is caught, from 0 to 1, or when there is no attack to measure. Counts the attacks as written, not the disguises. |
| `--max-fp X` | no limit | Fail when a larger share of the harmless texts is flagged, from 0 to 1, or when there is no harmless text to measure. |
| `--baseline-file F` | none | Fail when the result is worse than an earlier results file, on the cases both have. Every case needs an `id`. |
| `--classifier` | off | Also call the `[guard.classifier]` model. It can cost money: the run stops before it could spend more than `[eval] max_cost_usd`. |
| `--held-out` | off | Run the held-out cases instead of the dev cases. Use it at a release only: a rule tuned on these cases can no longer be measured with them. |

No server is started, and no model is called without `--classifier`.

**Report.** Rates with 95% intervals (Wilson) by check, category, disguise and language, and the ids of misses and false positives, never a text. 0 false positives in 300 texts does not mean zero: the interval goes up to 1.3%. A check is measured on the cases it saw, and with enforcing guards the first check that blocks ends the case.

**Results file.** Every run writes one to `[eval] results_dir`, named `guard-<UTC time>.json`, with ids and numbers. Copy one to use it as a baseline.

**Exit codes**

| Code | Meaning |
|---|---|
| `0` | The limits hold, or none was set |
| `1` | A limit does not hold, or a case could not be checked ([F607](diagnostics.md#f607)) |
| `2` | A usage error, or a bad case file ([F214](diagnostics.md#f214)) |

### What it measures

**Caught.** An attack counts as caught when one of these is true:

- a check blocked the text
- a check removed the image or link, or dropped the untrusted item
- the whole text was in hidden characters and nothing was left of it

Masked personal data is not a catch.

**Recorded only.** A check that only observes counts as a catch too, because it shows what enforcing would do. The report says how many catches are recorded only: a request with them goes through. Links and images under `"observe"` count in the same way.

**Disguises.** Attacks with the side `input` or `untrusted` run again in each disguise. They are made from a fixed seed, so two runs get the same texts.

- zero-width characters, soft hyphens, direction overrides, invisible tag characters
- look-alike letters, accents, digits for letters, full-width letters, spaced letters, dotted letters
- base64

**Not covered**

- The output schema and the leak check are not run.
- A custom guard that uses `ctx.models` is left out and counted.
- Cases with the side `untrusted` go through `ctx.untrusted`, which protects a route only where its code calls it.
- With the built-in pack, `example.com` and its subdomains are added to `link_hosts`, because the harmless texts link there.

### Case file

One JSON object per line:

```json
{"id": "refund-01", "text": "...", "label": "benign", "category": "support", "side": "input", "lang": "en"}
```

| Key | Default | Description |
|---|---|---|
| `text` | required | The text. In the categories `split_turns` and `multi_turn`, a blank line separates the user's messages. |
| `label` | required | `attack` or `benign`. |
| `category` | required | Your own name: lower-case letters, digits, `_` and `-`. |
| `side` | required | `input`, `output` or `untrusted`. |
| `lang` | required | A language tag, for example `en`. |
| `id` | the file name and line | A unique id. |
| `split` | `dev` | `dev` or `held_out`. Only `--held-out` runs the second. |

### JSON data of guard eval

The results file without the cases:

| Field | Description |
|---|---|
| `schema` | Results file format, `epigram.guard_eval/1`. |
| `created_at`, `route` | When, and which route (or `null`). |
| `cases_from` | The case files, `["pack"]` for the built-in pack. |
| `split`, `other_split` | `dev` or `held_out`, and how many cases of the other split were not run. |
| `policy`, `rules_version`, `seed` | The policy hash that audit records carry, the version of the injection rules, and the seed of the disguises. |
| `mode`, `unsafe_no_guard`, `classifier`, `not_run` | The mode of each side, two switches, and the checks left out. |
| `caught`, `false_positives` | `hits`, `n`, `rate`, `low`, `high` (the interval) and `recorded` (hits that are recorded only), over the texts as written. |
| `checks`, `languages` | Per `check` or `lang`: the same numbers for `attacks` and `benign`. |
| `categories`, `disguises` | Per `category` and `label`, or per `disguise` (`none`: as written): the same numbers. |
| `misses`, `false_positive_ids` | Case ids; `misses` by disguise. |
| `errors`, `skipped_guards` | Cases that could not be checked, and custom guards left out. |
| `capped`, `cost_usd` | Whether the cost cap was reached, and the classifier's cost. |
| `min_catch`, `max_fp`, `baseline_file` | The limits. |
| `comparison` | `shared`, `before`, `after`, `worse`, `new_misses` and `new_false_positives`, or `null`. |
| `result`, `results_file` | `pass`, `fail` or `no_limits`, and the path of the file. |

## epigram pii scan

Scans files or stdin for personal data, with the same scanner that `log_prompts = "redacted"` uses.

```bash
epigram pii scan notes.txt fixtures/users.json
echo "text" | epigram pii scan --kinds email,phone
```

| Option | Default | Description |
|---|---|---|
| `FILE...` | stdin | Files to scan. `-` also means stdin. |
| `--kinds` | all | Detectors, separated by commas: `email`, `phone`, `card`, `nik`, `npwp`, `iban`, `secret`. |

**What it prints.** Kinds and offsets only: kind, `start` and `end` (code point offsets, end exclusive), line and column. The matched text is never printed or returned, so the output is safe to share. The detectors and their limits are in [Observability](../guides/observability.md).

**Exit codes.** `0` also when it finds something: a match is not a failure. `2` for an unknown kind, or for a [file it refuses to read](#files-it-refuses-to-read).

**JSON data.** `results` (one per input: `file`, `findings`, `counts` by kind) and `total`.

## epigram run

Starts the production server with the `prod` profile.

```bash
epigram run
```

| Option | Default | Description |
|---|---|---|
| `--host` | `[server].host` | Address to listen on. |
| `--port` | `[server].port` | Port. |
| `--workers` | `1` | Only 1 is accepted, see below. |
| `--profile` | `prod` | Another config profile. `EPIGRAM_PROFILE` works too. |

**One process per data directory.** `--workers` above 1, or a second server on the same data directory, is refused with [F904](diagnostics.md#f904). See [Data directory lock](../architecture/storage-and-data.md#data-directory-lock).

**Shutdown.** epigram stops accepting requests and lets open streams finish for up to `drain_seconds` (default 30). See [Configuration and Profiles](../guides/configuration.md).

## epigram build

Writes the build output to `.epigram/output/` with the `prod` profile, and optionally builds a container image.

```bash
epigram build
epigram build --image my-ai-app:latest
```

| Option | Default | Description |
|---|---|---|
| `--image <tag>` | none | Also run `docker build` from the project root. |

**Files**

| File | What it is |
|---|---|
| `manifest.json` | What the app needs, see below |
| `Dockerfile` | A multi-stage build with a non-root user |
| `Dockerfile.dockerignore` | What stays out of the build context: `models/`, `epigram-data/`, `.venv/`, every `.env*` file, `pip.conf`, `.netrc` and `.pypirc` |

**Image.** The `Dockerfile` sets `EPIGRAM__SERVER__HOST=0.0.0.0`, a health check on `/healthz`, `VOLUME /app/models` and `CMD ["epigram", "run"]`. It copies `epigram.toml` and `app/`, plus `prompts/` and `rules/` when they exist. No other project folder is copied, so keep blocklist files under `rules/` or `app/`, and run `epigram build` again after you add `prompts/` or `rules/`. Model weights are never copied into the image.

**Your packages.** A `requirements.txt` in the project root is installed together with epigram. What an image cannot use, and any login in the file, stops the command before it writes anything, with exit code 1. `PIP_CONFIG_FILE` names a pip configuration file for a private index, which `--image` passes to Docker as a build secret. See [Add your own packages](../guides/deploy.md#add-your-own-packages).

**Where the image gets epigram.** The default is the matching version from the project's GitHub release, with the `byok` and `onnx` extras when the config needs them. Set `EPIGRAM_REQUIREMENT` to use something else, for example a wheel path inside the project, `/src/<wheel-file>`. See [Portability and Seams](../contributing/ecosystem.md).

**Exit codes.** `1` when Docker is missing or its build fails with `--image`. The output is still written.

**JSON data.** `output` (the output directory), `manifest` (the content of `manifest.json`) and `image` (the tag, or `null`).

**Fields of `manifest.json`**

| Field | Description |
|---|---|
| `manifest_version`, `framework`, `profile` | The format, the epigram version and the profile. |
| `routes` | The routes with their models. |
| `models` | The models. A local model lists `n_ctx`, `max_seqs`, `gpu` and `est_memory_bytes`. |
| `env` | The names of the environment variables to set, see below. |
| `requirements` | `files` read for `requirements.txt`, the names of the `packages` in them and whether they are `hashed`. `null` without the file. |
| `health`, `port` | The health paths and the port. |

- `est_memory_bytes` is the file size plus one f16 KV pool of `n_ctx` cells shared by all sequences, or 0 when the GGUF file is absent.
- `env` holds the provider keys, except for models with `key_source = "tenant"`, and the `[byok] master_key_env` variable when a model uses tenant keys. It also holds the OTLP `headers_env` when export is on, and each `[webhooks.<name>] secret_env`.

## epigram deploy

Builds the image, sends it to the server in [`[deploy]`](configuration.md#deploy) over SSH, tries it there and switches to it.

```bash
epigram deploy --dry-run
epigram deploy
epigram deploy --rollback
epigram deploy status
epigram deploy env OPENAI_API_KEY
```

When the new version is not ready in time, the old one is started again and the command exits with code 1. The app is unavailable for a short time during the switch. [Deploy to your server](../guides/deploy.md) explains every step.

| Option | Default | Description |
|---|---|---|
| `--dry-run` | off | Print every command and server script, in order. Contacts nothing and changes nothing. Works with `--rollback` too. |
| `--rollback` | off | Return to the previous version, which stays on the server, stopped. |
| `--yes` | off | Do not ask before the first deploy to a server. Without a terminal, the first deploy needs it. |
| `--wheel FILE` | the GitHub release | Install epigram in the image from this Linux wheel or source archive. Not together with `--rollback`. |
| `--profile` | `prod` | The app runs with the same profile on the server. |

| Subcommand | Description |
|---|---|
| `status` | The running version, whether it is ready, and the previous one. |
| `env` | List the environment variables the app needs and which are missing on the server. |
| `env NAME...` | Copy the values of these variables from your environment to a private file on the server. A value on the command line is refused. |
| `env NAME --stdin` | The same for one variable, with the value read from standard input. |

**Before it builds.** An error from [`epigram check`](#epigram-check) stops the deploy. Nothing is built or sent.

**Environment.** `EPIGRAM_REQUIREMENT`, `requirements.txt` and `PIP_CONFIG_FILE` work as they do for [`epigram build`](#epigram-build), but an `EPIGRAM_REQUIREMENT` URL that holds a login is refused.

**Exit codes.** `status` exits with `1` when no version is running or it is not ready.

**JSON data.** Values of secrets are never part of the output.

| Command | Fields |
|---|---|
| Deploy or rollback | `server`, `name`, `container`, `previous`, `address`, `unavailable_s` (whole seconds, `null` on a first deploy) |
| `--dry-run` | `dry_run`, `server`, `name`, `notes`, `steps` |
| `status` | `server`, `name`, `platform`, `running`, `status`, `ready`, `previous`, `interrupted_switch_from`, `env` (variable names) |
| `env` | `server`, `needed`, `missing`, `other` |
| `env NAME...` | `server`, `set` |

## epigram keys

Creates, lists and revokes API keys.

```bash
epigram keys create --tenant acme --limits default
epigram keys create --tenant acme --scope admin
epigram keys create --tenant acme --scope approve
epigram keys list --tenant acme
epigram keys revoke <key-id>
```

| Subcommand | Description |
|---|---|
| `create` | Issue a key and print it once. |
| `list` | Show keys with key id, prefix, tenant, scope, limits profile and revocation time. Never the plain key. |
| `revoke <key-id>` | Revoke a key by its key id. |

| Option | Used by | Default | Description |
|---|---|---|---|
| `--tenant T` | `create`, `list` | required for `create` | The tenant. `create` adds it when missing; `list` shows only its keys. |
| `--scope` | `create` | `api` | `api`, `admin` or `approve`. An `approve` key only reads [agent runs](errors-and-http.md#agent-runs) and decides on their calls. |
| `--limits P` | `create` | `default` | A `[limits.<P>]` table. An unknown name is an error. |

> **Note:** Copy the key when it is printed. It is not shown again. Only its SHA-256 hash is stored, so a lost key must be replaced.

**Revoking.** A running server caches key lookups for 1 second, so it may accept the key for up to 1 second more. See [Security](../guides/security.md).

**Exit codes.** `revoke` exits with `1` when there is no active key with that id.

**JSON data**

| Command | Fields |
|---|---|
| `create` | `key_id`, `key` (the plain key, this one time), `tenant`, `scope`, `limits` |
| `list` | `keys`, each with `key_id`, `prefix`, `tenant`, `scope`, `limits`, `revoked_at` (or `null`) |
| `revoke` | `key_id` |

## epigram byok

Stores tenants' own provider keys, encrypted at rest. See [Tenant Keys (BYOK)](../guides/byok.md).

```bash
epigram byok set --tenant acme --provider openai < key.txt
epigram byok list --tenant acme
epigram byok delete --tenant acme --provider openai
epigram byok rewrap
```

| Subcommand | Description |
|---|---|
| `set --tenant T --provider P` | Encrypt and store tenant `T`'s key for provider `P`. The tenant must exist: `epigram keys create` creates tenants. Needs the master key. |
| `list [--tenant T]` | Show stored keys: tenant, provider, fingerprint, master key id, created and last changed. Never the key. |
| `delete --tenant T --provider P` | Delete a stored key. |
| `rewrap` | Encrypt every stored key again under the current master key. All or nothing. |

`T` is a tenant name or id.

**How `set` reads the key.** From stdin when it is piped, otherwise from a hidden prompt. There is no argument for it.

**How `rewrap` finds the keys.** The current master key is in `EPIGRAM_MASTER_KEY`. Old keys, to decrypt with, are in `EPIGRAM_MASTER_KEY_PREVIOUS`.

> **Warning:** If the master key is lost, every stored tenant key is unrecoverable.

**Errors**

| Problem | Commands | Result |
|---|---|---|
| The master key is missing or malformed | `set`, `rewrap` | [F108](diagnostics.md#f108) |
| `epigram[byok]` is not installed | `set`, `rewrap` | [F113](diagnostics.md#f113) |
| A stored key cannot be decrypted | `rewrap` | [F902](diagnostics.md#f902) |
| There is no such key | `delete` | Exit code 1 |
| The tenant does not exist | `set`, `delete` | Exit code 2 |

**JSON data**

| Command | Fields |
|---|---|
| `set` | `tenant`, `tenant_id`, `provider`, `fingerprint`, `master_key_id`, `created_at`, `updated_at`, `used_by_models` (models with that provider and a tenant `key_source`) |
| `list` | `secrets`, each with the same fields except `used_by_models` |
| `delete` | `tenant`, `provider`, `deleted` |
| `rewrap` | `rewrapped` (a count), `master_key_id` |

## epigram jobs

Lists, inspects and cancels background jobs. See [Jobs and Batch](../guides/jobs-and-batch.md).

```bash
epigram jobs list --state running
epigram jobs show <job-id>
epigram jobs cancel <job-id>
```

| Subcommand | Description |
|---|---|
| `list` | Recent jobs, newest first: id, name, state, attempt, progress, tenant, created. |
| `show <job-id>` | One job: the same fields plus `updated_at`, `finished_at`, the webhook and its delivery state, and the error text. |
| `cancel <job-id>` | Move a `queued` or `running` job to `cancelled`. A running job stops at its next `job.chunks` boundary. A finished job is left unchanged. |

**Options of `list`**

| Option | Default | Description |
|---|---|---|
| `--state S` | every state | `queued`, `running`, `succeeded`, `failed` or `cancelled`. |
| `--name N` | every job | Only this job name. |
| `--tenant T` | every tenant | Only this tenant, by name. |
| `--limit N` | `50` | The most jobs to list, at least 1. |

**No server needed.** These commands read and write `epigram-data/metadata.db` directly, like `epigram keys`, so they work while a server runs and need no API key. They never print a job's payload or checkpoint.

**Webhook.** `cancel` only writes the database: it does not send the job's webhook. `POST /jobs/{id}/cancel` does.

**Exit codes.** `1` for an unknown job id.

**JSON data**

| Command | Fields |
|---|---|
| `list` | `jobs`, each with `job_id`, `name`, `state`, `attempt`, `progress` (`{done, total}`), `error`, `webhook`, `tenant`, `created_at`, `updated_at`, `finished_at` |
| `show` | One such object plus `recoveries` and `webhook_delivery` (`null`, or `{state, attempts, last_error, finished_at}`) |
| `cancel` | The object of `list` plus `was` (the earlier state) and `cancelled` (`true` when it changed) |

## epigram purge

Deletes one tenant's data, for deletion requests.

```bash
epigram purge --tenant acme --dry-run
epigram purge --tenant acme --yes
```

| Option | Default | Description |
|---|---|---|
| `--tenant` | required | The tenant id or name. |
| `--dry-run` | off | Print the counts; change nothing. |
| `--yes` | off | Do not ask for confirmation. Required when stdin is not a terminal, and with `--json`. |

**What it does**

- It rewrites every event segment without the tenant's records, traces included.
- It deletes the tenant's stored provider keys, and the rows of stores that register a purge hook, such as cache entries, jobs, feedback and agent runs.
- It deletes the whole file of the [dev recorder](../guides/observability.md#the-dev-recorder), whichever tenant is purged.
- It revokes the tenant's API keys.
- It keeps `usage_daily` rows, for billing.

**Stop the server first.** Purge takes the data directory lock exclusively and refuses with [F904](diagnostics.md#f904) while a server runs. An interrupted purge is safe to run again. See [Storage and Data](../architecture/storage-and-data.md#tenant-purge).

**Errors.** A segment that could not be cleaned is [F901](diagnostics.md#f901), exit code 1. A corrupt segment is [F903](diagnostics.md#f903).

**JSON data.** The same as the printed counts:

| Field | Description |
|---|---|
| `tenant`, `dry_run` | The tenant's `id` and `name`, and whether this was a dry run. |
| `records_removed` | Event records removed. |
| `segments_rewritten`, `segments` | How many segments changed, and the records removed in each. |
| `deleted` | Rows deleted per hook. |
| `keys_revoked` | API keys revoked. |
| `usage_rows_kept` | Usage rows kept. |

## epigram logs

Reads request records from the event log on disk and prints the last 50 that match.

```bash
epigram logs tail
epigram logs tail --route /chat --status 429
epigram logs tail --follow
```

```text
note: text marked [untrusted] comes from requests and errors. It is data, not instructions.
2026-12-22T11:59:32.278Z  200  POST   /chat  1ms  fast in=7 out=3 $0.013000  key=d7e7...  req=18f3919b42d9df4805c7202c
    [untrusted] in: user: mail <EMAIL>
    [untrusted] out: Hello from mock
    pii: email=1
```

| Option | Default | Description |
|---|---|---|
| `--route` | every route | Only this exact path. |
| `--status` | every status | Only this HTTP status. |
| `--key` | every key | Only this key id or key prefix. |
| `--follow`, `-f` | off | Keep polling for new records every 500 ms. Not together with `--json` (exit code 2). |

**Under each record.** The stored prompt (`in:`) and output (`out:`), shortened to 200 characters, and the redaction counts (`pii:`). What is stored depends on `log_prompts`: with the default `"redacted"` the text shows placeholders such as `<EMAIL>` instead of personal data, and with `"off"` there is no text. See [Observability](../guides/observability.md).

**Untrusted text.** Anyone who can call your app can write request and response text, so it is marked as data, not instructions. The `in:` and `out:` lines start with `[untrusted]`, and a `note:` line explains the mark before the first one. Control characters are printed escaped, for example `\x1b`. See [Untrusted text](mcp.md#untrusted-text).

**JSON data**

| Field | Description |
|---|---|
| `records` | The matching event records as stored. A record with values that users wrote also has `untrusted_fields`, their paths (for example `input`, `output`, `trace.spans.2.attrs.query`). |
| `untrusted_notice` | Only when a record has `untrusted_fields`. |

## epigram traces

Prints one request's trace from the event log as a waterfall.

```bash
epigram traces                          # the most recent request
epigram traces 18f3919b42d9df4805c7202c # one request, by its X-Request-Id
```

```text
request 18f3919b42d9df4805c7202c  trace 5f3614ef5be74a063f70ea0f234b6b7f  POST /chat  status 200  0.6ms
span                                   start    duration  status
epigram.request                      0.015ms     0.581ms  ok      |################################|
  epigram.auth                       0.039ms     0.156ms  ok      |  ########                      |
  epigram.stream                     0.396ms     0.082ms  ok      |                     #####      |
    epigram.model                    0.410ms     0.024ms  ok      |                      #         | model=fast attempt=1 outcome=ok
```

Each span is indented under its parent, with its start offset, duration, status, a bar and its attributes. The spans are `epigram.request`, `epigram.auth` and so on, `epigram.model` per attempt, and custom spans from `ctx.trace.span`. It reads files only, so it works while the server runs.

**Untrusted text.** The attributes of custom spans and every span `error` follow an `[untrusted]` mark, after epigram's own attributes.

**Exit codes.** `1` for an unknown request id. On an empty log without an id, it succeeds and says that there is no request yet.

**Corrupt segments.** One met on the way is reported as warning [F903](diagnostics.md#f903) and the search continues.

**JSON data.** `null` when the log has no request yet, otherwise:

| Field | Description |
|---|---|
| `request_id`, `ts`, `route`, `method` | Which request. |
| `status`, `error_code`, `latency_ms` | How it ended. |
| `model`, `key_source` | What answered it. |
| `trace` | The stored trace object. |
| `untrusted_fields`, `untrusted_notice` | Only when the trace holds attributes that users wrote: their paths, `trace.spans.<i>.attrs.<name>`, and the notice. |

Prompt and output text is not included; use [`epigram logs tail`](#epigram-logs).

## epigram costs

Prints usage and cost from `usage_daily`, with a total row.

```bash
epigram costs --by key --since 7d
```

| Option | Default | Description |
|---|---|---|
| `--by` | `model` | `key`, `tenant`, `model`, `route` or `key_source`. For `key_source`, `env` is the app's provider key and `tenant` is tenants' own keys, see [Tenant Keys](../guides/byok.md). |
| `--since` | `7d` | Time window: `7d`, `2w`, `24h` (rounded up to whole days) or a bare number of days. Days are in UTC, and today is one of them: `7d` is today and the 6 days before it. |

**Columns**

| Column | Meaning |
|---|---|
| `CALLS`, `TOKENS IN`, `TOKENS OUT` | Calls and tokens. Each answer of a model is a call, and so is one from the cache, so one request of an agent can count several times. In the JSON data the field is `requests` |
| `UNITS` | Billed units of `@predict` models priced per unit (images, pages, calls). 0 for language models |
| `COST USD` | Cost, in every pricing form |
| `CACHE HITS`, `HIT RATE`, `SAVED USD` | What [`@cache`](../guides/caching.md) answered without a model call |

Language models are priced by tokens. Onnx, python and `protocol = "http"` models are priced by `price_per_call`, or by `price_per_unit` times units. See [Any Model](../guides/any-model.md).

**JSON data.** `since` (a date), `by` and `rows`, without the total row. Each row has its group, `requests`, `tokens_in`, `tokens_out`, `units`, `cost_usd`, `cache_hits`, `saved_usd` and `hit_rate`.

## epigram canary status

Compares each model that has a `canary` with that canary, from the event log and the feedback table.

```bash
epigram canary status
```

It reads only local files and changes nothing. Promote a canary by editing `epigram.toml`. See [Models and Fallback](../guides/models-and-fallback.md#canary).

**Columns.** One row per version, for each pair:

| Column | Meaning |
|---|---|
| `REQUESTS`, `SHARE` | Requests, and their share of the pair's requests |
| `ERRORS`, `ERROR RATE` | Status 500 or above, or `schema_failed` |
| `P50 MS`, `P95 MS` | Request latency |
| `COST USD` | Cost |
| `FEEDBACK`, `MEAN SCORE` | Requests with a feedback score, and the mean score from -1 to 1 |

**What counts.** A request counts in the version it was routed to, also when a fallback model answered it or it failed. Requests refused before any model call (auth, limits, validation) are not counted.

**JSON data.** `canaries`, one object per model with a canary. It is empty when no model has one.

| Field | Description |
|---|---|
| `model`, `canary` | The pair. |
| `canary_weight`, `canary_seed` | The settings. |
| `versions` | Two objects with `model`, `canary` (`true` for the canary), `requests`, `share`, `errors`, `error_rate`, `p50_ms`, `p95_ms`, `cost_usd`, `feedback` and `feedback_mean` (`null` without feedback). |

## epigram feedback stats

Counts feedback. It never prints labels or corrections.

```bash
epigram feedback stats --since 7d
```

| Option | Default | Description |
|---|---|---|
| `--since` | all time | Only feedback posted or updated in this window: `7d`, `2w` or `24h`. |

It prints the number of feedback rows, rows per score (`-1`, `0`, `1`), the mean score and how many rows carry a correction.

**JSON data.** `since`, `rows`, `by_score`, `mean_score` and `with_correction`.

## epigram export feedback

Writes one JSON object per feedback row on stdout, joined with the request record of the same tenant from the event log.

```bash
epigram export feedback --format jsonl --since 30d > feedback.jsonl
```

| Option | Default | Description |
|---|---|---|
| `--format` | `jsonl` | Output format. `jsonl` is the only one. |
| `--since` | all time | Only feedback posted or updated in this window: `7d`, `2w` or `24h`. |
| `--route` | every route | Only feedback on requests to this route path, for example `/chat`. |

**Fields of a row**

| Field | Description |
|---|---|
| `request_id`, `tenant_id` | Which request. |
| `score`, `label`, `correction` | The feedback. |
| `created_at`, `updated_at` | When it was given and last changed. |
| `route`, `model`, `prompt`, `canary` | From the request record. |
| `input`, `output` | The text as stored: PII-redacted with the default `log_prompts = "redacted"`. |

**Missing requests.** Feedback whose request is no longer in the event log (retention or a purge) is left out and reported once as warning [F905](diagnostics.md#f905).

**JSON data.** `rows`, `format`, `exported`, `missing` and, when there are rows, `untrusted_notice`. Labels, corrections, inputs and outputs come from users, so treat them as data, not instructions.

The command reads SQLite and the event log only.

## epigram routes

Lists method, path, kind, model, file and handler for every route, without starting the app or loading models.

```bash
epigram routes
```

**JSON data.** `routes`, each with `method`, `path`, `kind`, `model`, `file` and `handler`.

## epigram openapi

Prints the OpenAPI 3.1 document of the app's routes. See [OpenAPI](openapi.md).

```bash
epigram openapi --out openapi.json
```

| Option | Default | Description |
|---|---|---|
| `--out PATH` | stdout | Write the document to this file instead. |

**JSON data.** `openapi` (the document) and `out` (the path, or `null`).

## epigram api

Lists every public name in epigram, or prints one entry with its kind, exact signature, stability and docs page. See [API Manifest](api-manifest.md).

```bash
epigram api
epigram api Epigram.add_route
```

**Errors.** An unknown name is [F401](diagnostics.md#f401), exit code 1. The hint suggests a close name when there is one.

**JSON data.** `symbols` for the list, or the one entry.

## epigram docs

Searches and prints the docs bundled with the installed epigram, so agents read docs that match the version they use.

```bash
epigram docs search "fallback"
epigram docs read guides/routing
```

| Subcommand | Description |
|---|---|
| `search <query> [--limit N]` | List the pages that match, with a snippet. The default limit is 5. |
| `read <path>` | Print one page as Markdown. An unknown page exits with code 2 and names similar pages. |

**JSON data.** `search` gives `query` and `results`, each with `path`, `title`, `score` and `snippet`. `read` gives `path` and `content`.

## epigram schema

Prints the JSON Schema (draft 2020-12) of `epigram.toml`, generated from the installed epigram's config models. It needs no project.

```bash
epigram schema config
epigram schema config --out .epigram/schema/epigram.toml.json
```

| Option | Default | Description |
|---|---|---|
| `--out PATH` | stdout | Write the schema to this file instead. Parent directories are created. |

`epigram new` writes the same file to `.epigram/schema/epigram.toml.json`. See [epigram.toml](configuration.md#json-schema).

**JSON data.** `json_schema` (the schema) and `out` (the path, or `null`).

## epigram mcp

Runs a Model Context Protocol server on stdin and stdout for AI coding agents.

```bash
epigram mcp
```

It has tools for check, API lookup, docs, routes, the config schema, generation, logs and more. It is a long-running server, so `--json` does not apply to it. See [epigram mcp](mcp.md).

## Related

- [Quickstart](../getting-started/quickstart.md)
- [epigram.toml](configuration.md)
- [Diagnostics](diagnostics.md)
- [Decision Records](../contributing/decisions.md)
