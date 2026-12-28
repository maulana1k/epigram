# Epigram

An agent-first Python framework for AI backends. You write route files; Epigram adds auth, rate limits, budgets,
streaming, fallback, guardrails, logs and evals. A C++20 core runs the hot paths, including a local inference engine
built on llama.cpp.

```python
# app/routes/chat/support.py
from epigram import chat, Chat, Context, stream
from app.services.kb import KnowledgeBase

@chat(model="fast", max_tokens=512)
async def post(req: Chat, ctx: Context, kb: KnowledgeBase) -> stream[str]:
    docs = await ctx.untrusted(await kb.search(req.last_user_text), source="kb")
    return ctx.model.stream([*req.messages[:-1], docs, req.messages[-1]], system="Answer from the documents.")
```

That file is a streaming endpoint at `POST /chat/support`. Routing, dependency injection, auth, rate limits, budgets,
fallback and logging come with it. A runnable version is in [`examples/support-bot`](examples/support-bot/).

> **Status:** v0.1.1 is the current release, a small update of the first public one. It is not on PyPI: install the package from the GitHub
> release ([Installation](docs/content/getting-started/installation.md)) or build from source (below). See the [Changelog](CHANGELOG.md) for known limitations.

## Quickstart

Build from source first. You need Python 3.11 or newer, a C++20 compiler, CMake, [uv](https://docs.astral.sh/uv/) and
git ([Installation](docs/content/getting-started/installation.md) has the details).

```bash
git clone https://github.com/maulana1k/epigram
cd epigram
git submodule update --init third_party/llama.cpp
make venv       # creates .venv and installs epigram in editable mode
make build      # compiles epigram-core and llama.cpp
source .venv/bin/activate
```

Then create and run a project next to the clone, not inside it. It starts on a mock model, so you need no API keys:

```bash
cd ..
epigram new my-ai-app --template chat
cd my-ai-app
epigram dev
```

`epigram dev` serves the app at `http://127.0.0.1:3000` and prints a dev admin key once. Studio, the dev UI, is at
`http://127.0.0.1:3000/_epigram`. The [Quickstart](docs/content/getting-started/quickstart.md) continues from here.

## What's in v0.1.0

| Area | What you get |
|---|---|
| Conventions | File-based routing, `@service` dependency injection, config profiles, a CLI, Studio |
| Model gateway | One API for hosted providers and local models, fallback chains, SSE streaming |
| Cost control | API keys, token-based rate limits, daily and monthly budgets, cost per key and per tenant |
| Local inference | Embedded llama.cpp with Metal, continuous batching, tenant-scoped prefix cache |
| Agent kit | `epigram check`, `epigram mcp`, diagnostic codes, `--json` output, kits for Claude Code, Grok Build and Codex |
| Guardrails | On by default: hidden characters and unlisted image addresses removed, provider keys masked, known injection wording recorded. Opt-in: blocking, PII masking (including Indonesian NIK and NPWP), blocklists, a safety model, schema output |
| Observability | Traces, metrics, PII-redacted logs, tenant purge |
| Quality | Versioned prompts, evals that gate CI, feedback, model canaries |
| Scale work | Exact cache, background jobs, job webhooks |
| Tools and agents | Your functions as tools, agent runs with limits on steps, time and cost, a person's approval before a tool changes data |
| Any model | `@predict` routes for ML and DL models, ONNX Runtime, a generic AI API adapter |

Not built yet: document search (RAG), semantic cache, LoRA fine-tuning, plugins and `epigram upgrade`. See the
[Roadmap](docs/content/contributing/roadmap.md).

Guards lower the risk. They do not stop prompt injection or jailbreaks: see the
[Guardrails](docs/content/guides/guardrails.md) guide for the limits of each check.

Development and all recorded measurements use macOS on Apple silicon with Metal. Measured numbers are on the
[Benchmarks](docs/content/contributing/benchmarks.md) page.

## Documentation

Read the docs at [maulana1k.github.io/epigram](https://maulana1k.github.io/epigram/). They are Markdown files in
[`docs/content/`](docs/content/), also readable on GitHub or as a local website (`make docs`, then `http://localhost:3000`).

- [Introduction](docs/content/getting-started/introduction.md)
- [Installation](docs/content/getting-started/installation.md)
- [Quickstart](docs/content/getting-started/quickstart.md)
- [Guardrails](docs/content/guides/guardrails.md)
- [Tools and Agents](docs/content/guides/tools-and-agents.md)
- [Studio](docs/content/studio/introduction.md)
- [Architecture overview](docs/content/architecture/overview.md)
- [Benchmarks](docs/content/contributing/benchmarks.md)
- [Roadmap](docs/content/contributing/roadmap.md)

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md). AI coding agents start with [AGENTS.md](AGENTS.md). To report a
vulnerability, see [SECURITY.md](SECURITY.md).

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
