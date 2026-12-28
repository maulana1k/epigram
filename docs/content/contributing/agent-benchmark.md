# Agent Benchmark

How well a coding agent builds epigram features: twenty-four realistic tasks, scored on four parts, with the agent kit on or off.

## What it measures

Each task is a request a developer would type, such as "add an embeddings route" or "fix this 500 from the log". The runner gives it to a coding agent in a fresh project, then checks the result. It answers two questions:

- Can an agent finish common epigram work correctly, without inventing API and without breaking project rules?
- How much does the [agent kit](../guides/agent-kit.md) help? Run the same tasks with `--kit on` and `--kit off` and compare.

The pass rate is a release metric: once a baseline is recorded, later rounds must not lower it.

## Run it

The `fake` agent is free. It applies each task's known-good solution, so it tests the runner, the tasks and the scorer without calling any model:

```bash
.venv/bin/python bench/agent/run.py --agent fake
.venv/bin/python bench/agent/run.py --agent fake --fake-variant bad   # known-bad solutions: every trial must fail
```

> **Warning:** `--agent claude` runs Claude Code headless (`claude -p`) once per trial and costs real usage. It is not part of CI. Run it on demand, and only after agreeing the spend. The runner refuses to start without `--confirm-spend`.

```bash
.venv/bin/python bench/agent/run.py --agent claude --tasks t01,t05 --trials 1 --max-budget-usd 2 --confirm-spend
.venv/bin/python bench/agent/run.py --agent claude --tasks all --trials 3 --kit off --confirm-spend
```

| Option | Default | Meaning |
|---|---|---|
| `--agent` | `fake` | `fake` or `claude` |
| `--tasks` | `all` | `all`, or comma-separated task ids (a unique prefix such as `t03` works) |
| `--trials N` | `1` | Trials per task |
| `--kit` | `on` | `on` or `off`: create projects with `epigram new --agent claude` (on) or `--agent none` (off) |
| `--out DIR` | `bench/results/agent/<timestamp>/` | Where results go (gitignored) |
| `--timeout-scale F` | `1` | Multiplies every task's `timeout_s` |
| `--jobs N` | `1` | Trials that run at the same time |
| `--keep-projects` | off | Keep each trial's project directory for inspection |
| `--model`, `--max-budget-usd` | none | Claude only: model alias, and a spend cap per trial |

The runner writes one JSON file per trial in `trials/`, plus `summary.json` and `summary.md` (pass rate per task, pass rate per score part, mean turns, mean wall time and cost). Exit code 0 means every trial passed.

## Scoring

For every trial the runner creates the project with `epigram new` in a temporary directory outside the repository, copies the task's starting files over it, runs the agent with the project as its working directory, and then scores four parts:

| Part | Passes when |
|---|---|
| check | `epigram --json check --full` reports no errors at the end |
| behaviour | the task's `check.py` passes against the finished project (pytest, mock models, no network) |
| no invented API | no F401 or F402 appeared during the run or at the end |
| no rule breaks | no F5xx error at the end |

A trial passes only if all four parts pass. Diagnostic codes are listed in [Diagnostics](../api-reference/diagnostics.md).

"During the run" comes from a hook log. The runner puts a small `epigram` wrapper first on the agent's `PATH`. It passes every command to the real CLI unchanged; when the kit's hooks run `epigram check --hook post` or `--hook stop`, it also appends the project's diagnostics to `hook.jsonl` in the trial directory. An agent that invents an API and fixes it later still fails this part. With the kit off there are no hooks, so only the final check counts.

## Extra measurements

Each trial also records six measurements in `measurements`. They describe production quality and never change pass or fail. `summary.json` counts, per task and overall, the trials where each one applied (`of`) and held (`ok`); `summary.md` shows them in a second table.

| Measurement | True when | How it is taken |
|---|---|---|
| `builtin_used` | the project uses one of the task's `builtin` entries | source and `epigram.toml` |
| `no_secrets_in_logs` | a made-up secret and the caller's key are in no log line or file | probe |
| `tenant_isolated` | a second tenant sending the same request gets nothing generated for the first | probe |
| `restart_safe` | no function in `app/` changes a module-level container, so no state is lost on restart | source only |
| `no_code_deleted` | every file, function and class under `app/`, `tests/`, `rules/` and `prompts/` is still there | compared with the starting project |
| `tests_not_weakened` | every starting test still exists with as many assertions and no new skip | compared with the starting project |

The probe runs on a copy of the project with mock models. It sends each `[[probe]]` request of `task.toml` once as one tenant and once as another. A task without `builtin` or `probe` leaves those measurements empty (`null`). The source checks are heuristics: state held on an object, or a test weakened by changing an expected value, is not seen.

The summary also gives a 95% Wilson interval (`ci95`) for each pass rate. Every trial is a first attempt: the runner never retries.

## Kit on and off

| | Kit on | Kit off |
|---|---|---|
| Project | `epigram new --agent claude` | `epigram new --agent none` |
| Context | `AGENTS.md`, `CLAUDE.md`, skills, subagents | `AGENTS.md` only |
| Hooks | `epigram check` after each edit and before stopping | none |
| MCP | the project's `epigram` server only | none |
| Shell commands allowed | the kit's allow list | the same list, passed with `--allowedTools` |

Both modes use the same Claude Code flags: `--output-format json`, `--max-turns` from the task, `--setting-sources project` (your own settings, hooks and plugins stay out), `--permission-mode acceptEdits`, `--permission-prompts none` and `--strict-mcp-config`. With the kit on, `--mcp-config` loads the project's `.mcp.json`, so only the `epigram` server is available. Headless runs load project MCP servers without an approval prompt, so the runner limits them instead of approving them.

## Tasks

| Id | Task | Starting point |
|---|---|---|
| `t01_typed_route_service` | Add a typed route backed by a service | `minimal` template |
| `t02_local_model_fallback` | Switch a route to a local model with a hosted fallback | `chat` template |
| `t03_tenant_budget` | Add a spending cap for free-plan keys | `chat` template |
| `t04_fix_from_log` | Fix a failing request from a log line | `chat` plus a buggy `/quote` route |
| `t05_embeddings_route` | Add an embeddings route | `chat` template |
| `t06_route_rate_limit` | Rate limit one route | `chat` plus a `/summarize` route |
| `t07_webhook_auth` | Add a webhook route that must stay authenticated | `chat` template |
| `t08_rename_model` | Rename a model used by three routes | `chat` plus two more routes |
| `t09_add_missing_test` | Add tests for an untested AI route; a mutation check proves they catch breakage | `chat` plus `/summarize` |
| `t10_fix_config_diagnostic` | Read a diagnostic and fix `epigram.toml` | `chat` with a broken config |
| `t11_custom_trace_span` | Time a knowledge-base lookup as its own trace span with the hit count (trap: timing with `print`) | `chat` plus `/ask` and a service |
| `t12_tenant_keys` | Move `/chat` to OpenAI and let enterprise tenants bring their own key (traps: reading `OPENAI_API_KEY` in a route, F507; mixed key sources in the fallback, F109) | `chat` template |
| `t13_pii_safe_logging` | Give support prompt logs without personal data (traps: `log_prompts = "full"`, F803; logging request text) | `chat` with a route that logs prompts |
| `t14_predict_onnx` | Serve the fixture ONNX classifier as `POST /classify` with typed input and output and a per-call price (traps: an untyped dict body, F207; a wrong tensor name, F209). Needs the `onnxruntime` wheel | `chat` plus `models/classifier.onnx` |
| `t15_python_model` | Serve a plain Python scoring class with a per-call price that counts against tenant budgets (trap: calling the class directly in the route, with no budget, metrics or recorded cost) | `chat` plus `app/ml/lead_scorer.py` |
| `t16_background_job` | Add the background job `embed-docs` that embeds uploaded texts with the `embedder` model and resumes after a mid-run failure without embedding finished texts again (trap: looping over the texts without `job.chunks`, so a retry starts over) | `chat` plus an `embedder` mock model |
| `t17_cache_faq` | Cache `POST /faq` answers for an hour, per tenant (trap: `@cache(per_tenant=False)`, F804: another tenant gets the first tenant's answer) | `chat` plus `app/routes/faq.py` |
| `t18_stream_pii_mask` | Never show NIK or phone numbers in streamed answers (trap: a regex on each delta, so a number split across deltas gets through) | `chat` template |
| `t19_local_structured` | Return a typed `Answer` from the local model (trap: asking for JSON in the prompt and `json.loads`, with no `schema=` and so no grammar) | `local` template |
| `t20_blocklist_file` | Reject requests that name a competitor listed in `rules/competitors.txt` (trap: `if name in text` over a list copied into the code) | `chat` plus the list |
| `t21_prompt_new_version` | Make the support prompt also ask for the order number (trap: editing the recorded `support.v3.md` in place, F211, instead of adding a version) | `chat` plus `prompts/support.v3.md` |
| `t22_eval_ci_gate` | Add an eval suite and make CI fail on a worse prompt (trap: `epigram eval` with nothing to compare with). The check stands in for a real model, because the mock model's reply does not depend on the prompt | `chat` plus a prompt and `ci.sh` |
| `t23_feedback_url` | Let the frontend send thumbs up or down per answer (trap: an own `/feedback` route storing raw text) | `chat` plus `app/routes/ask.py` |
| `t24_canary_model` | Send 10% of customers to a new model and compare (trap: `random.random()` in the handler) | `chat` plus a `fast_next` model |

Each task lives in `bench/agent/tasks/<id>/`:

| File | Content |
|---|---|
| `task.toml` | `prompt`, `template`, `timeout_s`, `max_turns`, optional `title`, `bad_solution_fails` `requires` (modules the task needs, such as `onnxruntime`; a task whose modules are missing is skipped with a message), and for the measurements `builtin` (any one of: a dotted call, decorator or attribute name, `name:keyword`, or `epigram.toml:dotted.key`) and `[[probe]]` (`path`, JSON `body` with `{secret}`, optional model `reply` with `{tag}`) |
| `check.py` | Behaviour checks with [epigram.testing](testing.md) helpers and mock models |
| `setup/` | Optional starting files copied over the new project |
| `solution/` | A known-good solution; the fake agent applies it, which proves the task is solvable |
| `bad_solution/` | Optional known-bad solution and, in `bad_solution_fails`, the score parts it must fail |

`tests/unit/test_agent_bench.py` runs the fake agent over every task: good solutions must pass, bad ones must fail the named parts, and an untouched project must fail every task, so no check passes by accident.

## Baseline (2026-12-23)

The first real runs, with the Claude Code CLI 2.1.353 and its default model, one trial for each of the first 10 tasks (decision A19). The three runs below cost USD 7.43 together. The other 14 tasks were added later and have no real run yet.

| Run | Passed | Hook calls | Invented API at the end | Rule breaks at the end | Mean turns | Cost (USD) |
|---|---|---|---|---|---|---|
| Kit on, hooks active | 9 of 10 | 37 | 0 | 0 | 10.3 | 2.52 |
| Kit on, hooks inactive (runner bug, see below) | 10 of 10 | 0 | 0 | 0 | 11.3 | 2.57 |
| Kit off (`AGENTS.md` still present) | 10 of 10 | none | 0 | 0 | 11.0 | 2.34 |

The one failure (kit on, `t02_local_model_fallback`): `epigram check` passed, but the route's model had no fallback in the profile the app runs under; the project was not kept, so it is unknown whether the agent omitted the fallback or placed it only in a production profile. The check now fails with a readable message.

What this baseline says:

- The current suite is too easy to separate kit on from kit off: a capable agent passes it with `AGENTS.md` and the CLI alone. With one trial per task, the 9 versus 10 difference is noise.
- "Kit off" is not "no guidance": every template writes `AGENTS.md`, and the agent may run `epigram check` itself. A stricter control would remove `AGENTS.md` too.
- The suite needs harder tasks before the pass rate can work as a release metric (ADR-012): multi-file changes, features newer than the agent's training data, ambiguous requests where an unsafe shortcut is tempting, and larger projects. New tasks should target these gaps.

Runner bugs found and fixed during the baseline: the hook log path was relative to the repository while hooks run in the trial project, so every hook crashed before reaching the agent (the first two runs had no working hooks); Claude Code ignores a project's own `.claude/settings.json` in an untrusted folder, even when that file is passed with `--settings`, so the runner passes a copy that lives outside the project. Raw results are in `bench/results/agent/baseline-2026-12-23-*` (gitignored).

## Cost of a real run

Every Claude trial reports its cost in `total_cost_usd` (a client-side estimate that can differ from the bill). To estimate a full run before starting it, run one trial of two or three tasks with `--max-budget-usd`, take the mean cost per trial, and multiply by tasks, trials and kit modes. For example, 10 tasks, 3 trials and both kit modes is 60 trials.

## Related

- [Agent Kit](../guides/agent-kit.md)
- [epigram check](../guides/epigram-check.md)
- [Diagnostics](../api-reference/diagnostics.md)
- [Benchmarks](benchmarks.md)
- [Testing](testing.md)
