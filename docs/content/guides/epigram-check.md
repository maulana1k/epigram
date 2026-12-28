# epigram check

`epigram check` reads your project the way startup does and reports every mistake it finds, before the app runs.

It starts no server, opens no storage and loads no model. Every problem is a [diagnostic](../api-reference/diagnostics.md) with a stable code such as `F512`.

## Run it

Run it after every change. A problem names the file, the line, the code and what to do:

```bash
epigram check
```

```text
app/routes/chat.py:8: error F512: every caller shares HISTORY, so one user's messages go into another user's request
  hint: use req.messages, or store each conversation under its own key
```

Below the problems you see one line per stage. A clean project ends like this:

```text
STAGE      STATUS   MS
---------  -------  --
config     ok       37
discovery  ok       56
api        ok       1
rules      ok       4
policy     ok       2
models     skipped  0
evals      skipped  0
types      skipped  0
tests      skipped  0

0 error(s), 0 warning(s), 0 info
```

Run the full check before you say that work is done:

```bash
epigram check --full
```

It adds the last four stages: ONNX models, eval suites, the type checker and your tests.

The exit code is 1 when there is an error, and 0 otherwise. Warnings and info do not fail the check.

| Command | Use it to |
|---|---|
| `epigram check app/routes` | See source problems in some files or folders only |
| `epigram check --json` | Get one JSON object, for scripts and agents |
| `epigram check --owned` | List what your project took over from Epigram. See [Owned code](owned-code.md) |

Paths limit the `api` and `rules` stages. `config` and `discovery` always cover the whole project, because a change in one file can break routes elsewhere.

## What it checks

| Stage | What it finds | Codes |
|---|---|---|
| `config` | Every problem in `epigram.toml`, not only the first | F1xx |
| `discovery` | Files that do not import, duplicate routes, parameters Epigram cannot fill | F2xx, F3xx |
| `api` | Unknown Epigram names, options, models, guards and prompts | F4xx |
| `rules` | Broken project rules, listed below | F5xx |
| `policy` | Weakened security settings and [owned code](owned-code.md) | F7xx, F8xx |
| `models` (`--full`) | Wrong tensor names for ONNX models | F209 |
| `evals` (`--full`) | Broken eval suites and prompt files | F210, F213, F605 |
| `types` (`--full`) | Type errors from pyright or mypy | F602 |
| `tests` (`--full`) | Failing tests, one entry each | F601 |

- **`api`** reads the source text, so it sees model names that are written as text, such as `@chat(model="fast")`.
- **`models`** is skipped when no ONNX model can be loaded. See [Any Model](any-model.md).
- **`types`** reports F603 and is skipped when neither pyright nor mypy is installed.

[Diagnostics](../api-reference/diagnostics.md) describes every code.

## Project rules

These rules keep an app safe and testable. "Warning" means that the rule does not fail the check.

| Code | Rule | Level |
|---|---|---|
| F501 | No provider SDK (`openai`, `anthropic`) under `app/`. Call `ctx.model` | Error |
| F502 | No secrets in code. Read them from the environment | Error |
| F503 | Every AI route has a test | Warning |
| F504 | No blocking calls (`time.sleep`, `requests`) in `async def` | Error |
| F505 | Services do not import routes | Warning |
| F506 | No personal data in code, tests or fixtures | Warning |
| F507 | No reading of provider key variables in `app/` | Warning |
| F508 | Every prompt has an eval suite | Warning |
| F509 | No long prompt text in route files. Use `prompts/` | Warning |
| F510 | Your own forbidden imports, see below | Error |
| F511 | `app/domain/` does no I/O. See [Hexagonal Layout](architecture-hexagonal.md#rules) | Error |
| F520 | Imported packages are listed in [`requirements.txt`](deploy.md#add-your-own-packages) | Warning |

The next rules find bugs that pass a simple test and then fail with real users:

| Code | The mistake | What happens |
|---|---|---|
| F512 | Messages kept in a module variable | One user's text goes into another user's request |
| F513 | A model call or `job.save()` without `await` | It never runs, and nothing fails |
| F514 | `asyncio.create_task` that nothing keeps | Errors stay hidden, a restart loses the work (warning) |
| F515 | Request text inside your system message | A user can replace your instructions (warning) |
| F516 | `except BaseException` around a model call | The model works on after the user stopped it |
| F517 | Tenant data under `@cache(per_tenant=False)` | One tenant gets another tenant's answer |
| F518 | Model output in `eval`, a shell command or SQL | A prompt can run code on your server |
| F519 | Job chunks larger than one `embed` call takes | Short lists pass, longer lists always fail |

F512 to F519 follow values inside one function and stay quiet when the code is not clear, so they miss some bugs. A clean check does not prove that the app is safe. Keep your tests and reviews.

[Project rules](../api-reference/diagnostics.md#project-rules-f5xx) says exactly what each rule matches.

## Change the rules

Use `[check]` in `epigram.toml`:

```toml
[check]
disable = ["F503"]
severity = { F504 = "warning" }

[[check.forbid_import]]
module = "boto3"
in = "app/routes"
message = "call storage through app/services/storage.py"
```

The first two lines turn a rule off and make another one softer. The table adds a rule of your team, reported as F510:

```text
app/routes/s.py:1: error F510: call storage through app/services/storage.py
  hint: [[check.forbid_import]] forbids 'boto3' in 'app/routes'
```

Each rule you turn off or soften is reported as warning F802 on every run, so a reviewer sees it. See [epigram.toml](../api-reference/configuration.md#check).

## Run eval suites in the check

```toml
[check]
eval = true
```

`epigram check --full` then runs every valid eval suite once on the mock model, in a child process with a temporary data folder. Calls to hosted models are blocked, so it costs nothing.

- It proves that the suites run. A case that ends in an error is F605.
- It does not judge scores, because the mock model gives the same answer to every prompt.
- It leaves out `llm_judge` checks, which the mock cannot answer.
- A suite for a route runs the route handler for real.

To compare quality, use [`epigram eval`](prompts-evals-feedback.md#run-evals).

## Use it in CI and before a commit

In CI, run `epigram check --full --profile prod`, so the check reads your production settings. The exit code fails the job. The workflow of new projects from the `chat` template does this.

For a check before each commit, save this as `.git/hooks/pre-commit` and make it executable with `chmod +x .git/hooks/pre-commit`:

```bash
#!/bin/sh
epigram check
```

## Use it from an AI coding agent

The [agent kits](agent-kit.md) run the check in two hooks, so the agent gets the errors without being asked:

| Hook | Command | What it checks |
|---|---|---|
| After an edit | `epigram check --hook post` | The files that the agent changed |
| Before the agent stops | `epigram check --hook stop` | The whole project, with `--full` |

A hook reads the agent's JSON on stdin and prints problems on stderr:

| Exit code | Meaning |
|---|---|
| 0 | No errors, or nothing to check |
| 2 | There are errors, and the agent should fix them |

You can try one by hand:

```bash
echo '{"tool_input":{"file_path":"app/routes/slow.py"}}' | epigram check --hook post; echo "exit $?"
```

```text
app/routes/slow.py:5: error F504: blocking call time.sleep() inside async function 'get': all other requests wait for it
  hint: write `await asyncio.sleep(...)`
exit 2
```

The rules of the hooks:

- **Which files.** `post` reads `tool_input.file_path`, or the file names in an `apply_patch` text. It ignores files that are not Python or TOML, and files outside the project. After an edit of `epigram.toml`, or a deleted file, it checks the whole project.
- **The stop hook blocks once.** When stdin holds `"stop_hook_active": true`, it prints one line about the errors that are left and exits 0, so an agent that is stuck can still stop.
- **Which project.** The first of these that leads to an `epigram.toml`, in the folder itself or above it: `--root`, `cwd` in the JSON, `$CLAUDE_PROJECT_DIR`, the working directory.
- **Never exit 2 by mistake.** With no project, or an unknown option, a hook prints a note on stderr and exits 0.
- **Grok Build** reads JSON instead of exit codes. `post` prints errors and exits 0. `stop` prints one `{"followup_message": ...}`, which Grok Build sends to the agent as the next message, once.

An agent can also call the `epigram_check` tool of [epigram mcp](../api-reference/mcp.md). To connect an agent that has no kit, see [Manual setup](manual-setup.md).

## Related

- [Diagnostics](../api-reference/diagnostics.md)
- [CLI](../api-reference/cli.md#epigram-check)
- [Owned code](owned-code.md)
