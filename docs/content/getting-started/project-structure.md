# Project Structure

The folders of an Epigram app, what goes in each one, and which files to commit.

## A new project

`epigram new my-ai-app` writes this:

```text
my-ai-app/
  epigram.toml                  settings
  app/
    routes/chat.py            POST /chat
    routes/escalate.py        POST /escalate
    services/                 shared logic (empty)
    domain/support.py         business logic
    ports/tickets.py          interface to a helpdesk
    adapters/tickets/fake.py  in-memory helpdesk
  tests/                      tests for both routes
  AGENTS.md                   rules for coding agents
  README.md
  .gitignore
  .github/workflows/eval.yml  runs the check, your tests and your evals in CI
  .epigram/                   generated: config schema, agent lock file
```

Epigram finds everything under `app/` when it starts, so there is nothing to register.

Pick another start with `--template`:

| Template | What you get |
|---|---|
| `chat` (default) | The project above, on a mock model that needs no key |
| `minimal` | One plain route, `GET /`, and no model |
| `local` | `POST /chat` on a GGUF model file that you put in `models/` |

An agent kit adds files too, for example `CLAUDE.md` and `.claude/`. See [Agent kit](../guides/agent-kit.md).

## Your code

Everything here is yours. Create a folder when you need it.

| Folder | Holds | Guide |
|---|---|---|
| `app/routes/` | One file per URL | [File-based Routing](../guides/routing.md) |
| `app/services/` | Shared logic, as `@service` classes | [Services](../guides/services.md) |
| `app/domain/` | Business logic without framework imports | [Hexagonal Layout](../guides/architecture-hexagonal.md) |
| `app/ports/` | One interface per external system | [Hexagonal Layout](../guides/architecture-hexagonal.md) |
| `app/adapters/` | The classes behind those interfaces | [Hexagonal Layout](../guides/architecture-hexagonal.md) |
| `app/jobs/` | Background jobs, marked `@job` | [Jobs and Batch](../guides/jobs-and-batch.md) |
| `app/tools/` | Functions a model may call, marked `@tool` | [Tools and Agents](../guides/tools-and-agents.md) |
| `app/guards/` | Your own guard functions | [Custom guards](../guides/guardrails.md#custom-guards) |
| `app/ml/` | Python model classes for `@predict` | [Any Model](../guides/any-model.md) |
| `prompts/` | Versioned prompt templates | [Prompts](../guides/prompts-evals-feedback.md) |
| `evals/` | Eval suites and their baselines | [Evals](../guides/prompts-evals-feedback.md) |
| `tests/` | Tests, run with `epigram test` | [epigram test](../api-reference/cli.md#epigram-test) |

`epigram generate` writes a starting file for most of them, for example `epigram generate job embed-docs`. See [CLI](../api-reference/cli.md#epigram-generate).

## Settings files

- **`epigram.toml`** holds all settings: server, storage, providers, models, limits and profiles. It never holds a secret, only the names of the environment variables that do. See [Configuration and Profiles](../guides/configuration.md).
- **`requirements.txt`** is optional. It lists the Python packages your app imports besides Epigram, one per line. `epigram build` and `epigram deploy` install them in the image. See [Add your own packages](../guides/deploy.md#add-your-own-packages).

## What to commit

| Path | Commit it? | Why |
|---|---|---|
| `app/`, `tests/`, `epigram.toml` | Yes | Your app |
| `prompts/`, `evals/` | Yes | Regression tests for prompts and models |
| `.epigram/agent.lock`, `.epigram/schema/` | Yes | Used by the agent kit and your editor |
| `.epigram/ledger.json` | Yes | Shows reviewers what you [own](../guides/owned-code.md) |
| Rest of `.epigram/` | No | Build output and console history |
| `epigram-data/` | No | API key hashes and request logs |
| `models/*.gguf` | No | Large files |
| `.env` | No | Secrets |

The `.gitignore` that `epigram new` writes already does this.

## epigram-data/

Epigram writes its runtime data here. `[storage].path` moves it. Do not edit it by hand.

```text
epigram-data/
  metadata.db   SQLite: keys, tenants, usage, jobs, agent runs
  events/       request log, in append-only segments
  dev-key.txt   the dev admin key (written by epigram dev, mode 0600)
```

Back it up to keep your keys and history. See [Storage and Data](../architecture/storage-and-data.md).

> **Warning:** `epigram-data/` holds hashed API keys, request logs, the conversations of agent runs and the plain dev admin key. Treat it as sensitive data and restrict access to it.

## models/

GGUF files for the [local engine](../guides/local-models.md). They are never copied into a container image: mount the folder when you run the container.

## .epigram/

Files that Epigram generates. `epigram build` writes `.epigram/output/`: a `manifest.json`, a `Dockerfile` and a `Dockerfile.dockerignore`. See [Portability and Seams](../contributing/ecosystem.md). `epigram console` keeps its history in `.epigram/console_history`.

## Related

- [Quickstart](quickstart.md)
- `examples/support-bot/` in the repository, a complete small app with this layout
- [epigram.toml](../api-reference/configuration.md)
