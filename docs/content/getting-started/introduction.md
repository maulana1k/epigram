# Introduction

Epigram is a Python framework for AI backends: you write one file per endpoint, and Epigram adds the model connection and the parts around it.

## What Epigram is

Epigram does for AI backends what Next.js, NestJS and Spring Boot do for web apps. It gives you one project layout and the production parts already set up.

```python
# app/routes/chat/support.py
from epigram import chat, Chat, Context, stream

@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
```

That file is a complete streaming endpoint at `POST /chat/support`. There is no app object to create and no route to register: the file path is the URL. `fast` is a name you give a model in `epigram.toml`. It can be a hosted model behind a provider API, or a model running on your own machine.

The endpoint checks API keys, rate limits, budgets and guardrails on every request, and logs each request with its cost.

[Quickstart](quickstart.md) takes you from an empty folder to a running endpoint like this one, with no provider key.

## Who it is for

Solo developers, startups and product teams that put AI features in front of real users. Epigram is built for projects where a coding agent writes most of the code, and it works the same when you write it by hand.

## What is included

| Part | What it does | Guide |
|---|---|---|
| Conventions | File routing, dependency injection, profiles, CLI | [File-based Routing](../guides/routing.md) |
| Streaming | Server-sent events or JSON, from the same handler | [Routes and Streaming](../guides/routes-and-streaming.md) |
| Model gateway | Hosted providers behind one API, fallback, costs | [Models and Fallback](../guides/models-and-fallback.md) |
| Security basics | API keys, tenants, rate limits, budgets | [Security](../guides/security.md) |
| Local inference | Embedded llama.cpp, continuous batching, prefix cache | [Local Models](../guides/local-models.md) |
| Any model | Typed routes for ML and DL models and other AI APIs | [Any Model](../guides/any-model.md) |
| Guardrails | Checks on input and output, schema output | [Guardrails](../guides/guardrails.md) |
| Observability | Traces, metrics, redacted logs | [Observability](../guides/observability.md) |
| Prompts and evals | Versioned prompts, evals that gate CI, feedback | [Prompts, Evals and Feedback](../guides/prompts-evals-feedback.md) |
| Cache | Exact response cache | [Caching](../guides/caching.md) |
| Jobs | Background jobs and job webhooks | [Jobs and Batch](../guides/jobs-and-batch.md) |
| Tools and agents | Tools the model may call, agent runs with limits, approval before a change | [Tools and Agents](../guides/tools-and-agents.md) |
| Studio | A local dashboard, served by the dev server | [epigram Studio](../studio/introduction.md) |
| Agent kit | Rules, checks and lookup tools for coding agents | [Build with an AI agent](../guides/build-with-an-ai-agent.md) |

> **Planned:** The semantic cache and RAG (M6b) and LoRA fine-tuning (M7) are not built yet. See [Roadmap](../contributing/roadmap.md).

## If you know another framework

| You know | In Epigram |
|---|---|
| Next.js file router | Files under `app/routes/`. See [File-based Routing](../guides/routing.md) |
| NestJS providers, Spring beans | `@service` classes. See [Services and Dependency Injection](../guides/services.md) |
| Spring profiles, `.env` per stage | `[profile.<name>]` tables. See [Configuration and Profiles](../guides/configuration.md) |
| `next dev`, `next build` | `epigram dev`, `epigram build` |

## How it differs from other tools

| Need | Existing tools | What Epigram does differently |
|---|---|---|
| Web framework | FastAPI, NestJS | Conventions and streaming made for AI routes |
| Model gateway | LiteLLM, cloud gateways | Runs inside your app, with one API for hosted and local models |
| Local serving | llama.cpp server, vLLM, Ollama | The engine runs inside your app |
| Tracking and evals | MLflow, Langfuse, promptfoo | Built in, and local by default |

For a feature by feature table with sources, see [Comparison](comparison.md).

## Design principles

1. **Conventions over configuration.** The common case needs no setup code. There is an escape hatch for the rest.
2. **Batteries included.** The parts in the table above are connected by default.
3. **Fast where it counts.** The hot paths run in C++. [Benchmarks](../contributing/benchmarks.md) compares local inference with llama.cpp's own server, and shows where Epigram is slower as well as where it is faster.
4. **Built for AI coding agents.** Rules, conventions and checks are part of the framework, and `epigram check` reports mistakes with a stable code. The project is judged by how reliably an agent builds a correct app on it (decision ADR-012).
5. **Projects evolve with the framework.** Epigram never changes your own code. When you take over something Epigram manages, a [ledger](../guides/owned-code.md) records it (decision ADR-013). Automatic project upgrades between versions are planned (decision A10).
6. **Any AI model.** LLMs, classic machine learning, deep learning and calls to an AI provider's API share one pipeline (decision ADR-014).
7. **Portable.** Apps run on any container host. Services around the open-source framework may be considered later, and nothing is committed. See [Portability and Seams](../contributing/ecosystem.md).

## What Epigram does not do

- No guarantee against prompt injection or jailbreaks. Guardrails lower the risk, they do not remove it.
- No clustering across machines inside the framework. Scale by running more instances.
- No own math kernels for models. llama.cpp is the first engine.
- No full training framework. Training will be limited to LoRA adapters (M7, planned).

## Status

v0.1.0 is the first public release. It includes milestones M0 to M5, M8 and most of M6 (exact cache, jobs, job webhooks, tools and agent runs), plus the agent kit. No package is published yet, so you [install from source](installation.md). The [Roadmap](../contributing/roadmap.md) lists the milestones and what is planned next.

## Next steps

- [Installation](installation.md) builds Epigram from source.
- [Quickstart](quickstart.md) builds a streaming endpoint step by step.
