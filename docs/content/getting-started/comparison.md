# Comparison

What Epigram, FastAPI, LangChain, LiteLLM and Pydantic AI each include, with a source for every claim.

The facts come from each project's own documentation, read on 27 December 2026. These projects change quickly, so check their pages before you decide. "No" means that the pages we read describe no built-in feature for it.

## Which one fits

| You want | Good choice |
|---|---|
| An AI backend with customer keys, budgets, guardrails and local models in one app | Epigram |
| A general web API with no AI parts | FastAPI |
| Agents with tools and document search today, and many integrations | LangChain |
| One gateway that many apps and teams share, for 100 or more providers | LiteLLM |
| Typed agents with tools inside an app you already have | Pydantic AI |

You can also combine them. Epigram calls a LiteLLM gateway like any OpenAI-compatible server: see [Models and Fallback](../guides/models-and-fallback.md).

## Run your app

| | Epigram | FastAPI | LangChain | LiteLLM | Pydantic AI |
|---|---|---|---|---|---|
| HTTP routes for your app | **Yes**. One file per route | **Yes**. Routes in code | **Partly**. Agent Server, with a LangSmith licence | **No**. A gateway that your app calls | **Partly**. Web chat only |
| Local language models | **Yes**. Run inside your app | **No** | **Partly**. Through an integration | **Partly**. Through a separate model server | **Partly**. Through a separate model server |
| Runs without extra services | **Yes**. Data in SQLite files | **Yes** | **Partly**. Agent Server needs PostgreSQL and Redis | **Partly**. Keys and spend need PostgreSQL | **Partly**. Shared budgets need Redis or PostgreSQL |

## Control access and cost

| | Epigram | FastAPI | LangChain | LiteLLM | Pydantic AI |
|---|---|---|---|---|---|
| Customer keys and rate limits | **Yes** | **No** | **No** | **Yes** | **No** |
| Spending limits | **Yes**. Refuses a call that could go over | **No** | **Partly**. Limits the number of calls | **Yes**. Can go slightly over by default | **Partly**. Stops after the call that goes over |
| Personal data masking | **Yes**. Also while the answer streams | **No** | **Partly**. Streamed answers arrive in one piece | **Yes**. Also while the answer streams | **Partly**. Holds each streamed part until complete |

## Improve and debug

| | Epigram | FastAPI | LangChain | LiteLLM | Pydantic AI |
|---|---|---|---|---|---|
| Evals | **Yes**. Can fail your CI | **No** | **Yes**. AgentEvals and LangSmith | **Yes**. Lens, a companion service | **Yes**. Pydantic Evals |
| Traces and dashboard | **Yes**. Studio, local and without an account | **No** | **Partly**. Studio, with a LangSmith account | **Yes**. Admin UI | **Partly**. Logfire, or an OpenTelemetry tool |
| Help for coding agents | **Yes**. Skills, hooks, MCP and project checks | **Partly**. Skill | **Partly**. Docs over MCP | **Partly**. Skills and docs over MCP | **Partly**. Skill |

## Build agents

| | Epigram | FastAPI | LangChain | LiteLLM | Pydantic AI |
|---|---|---|---|---|---|
| Tools and agent loops | **Yes**. A tool that changes data waits for approval | **No** | **Yes** | **Partly**. In beta | **Yes** |
| Document search (RAG) | **Planned**. Next milestone | **No** | **Yes**. Many integrations | **Partly**. Connects to vector stores | **Partly**. Embeddings and an example |

## Details

### Spending limits

- **Epigram** reserves the highest expected cost before a call and refuses the call when it could pass the budget. The input size is an estimate, so spend can still pass a budget by the error of that estimate. See [Security](../guides/security.md).
- **LiteLLM** also reserves an estimated cost. By default, a request with less room left than its cost is let through, and a setting refuses it instead ([budget reservation](https://docs.litellm.ai/docs/proxy/budget_reservation)).
- **Pydantic AI** adds up the cost after each response and refuses the next request. Requests that run at the same time can each pass the check ([spend](https://pydantic.dev/docs/ai/harness/spend/)).
- **LangChain** has a limit on the number of model calls ([built-in middleware](https://docs.langchain.com/oss/python/langchain/middleware/built-in)).

### Personal data masking

- **Epigram** finds emails, phone numbers, card numbers and Indonesian ID and tax numbers. It holds back a few bytes while the answer streams, so a number that is split between two pieces is still masked. See [Guardrails](../guides/guardrails.md).
- **LiteLLM** has a built-in filter that checks each piece of a streamed answer ([content filter](https://docs.litellm.ai/docs/proxy/guardrails/litellm_content_filter)). It can also use Presidio, which runs in its own containers ([PII masking](https://docs.litellm.ai/docs/proxy/guardrails/pii_masking_v2)).
- **LangChain** masks the answer before it is sent, and the answer then arrives as one message ([guardrails](https://docs.langchain.com/oss/python/langchain/guardrails)).
- **Pydantic AI** holds each text part until it is complete, then checks it ([guardrails](https://pydantic.dev/docs/ai/harness/guardrails/)).

### Local language models

- **Epigram** runs llama.cpp inside your app. See [Local Models](../guides/local-models.md).
- **LiteLLM** sends each request to a provider or a model server ([gateway](https://docs.litellm.ai/docs/simple_proxy)).
- **Pydantic AI** reaches local models through Ollama ([Ollama](https://pydantic.dev/docs/ai/models/ollama/)).
- **LangChain** lists its options under [chat model integrations](https://docs.langchain.com/oss/python/integrations/chat).

### Serving and extra services

- **LangChain** is a library. Its own server for production is Agent Server, which needs PostgreSQL, Redis and a LangSmith licence key when you host it yourself ([standalone server](https://docs.langchain.com/langsmith/deploy-standalone-server)).
- **LiteLLM** needs PostgreSQL for customer keys and spend ([virtual keys](https://docs.litellm.ai/docs/proxy/virtual_keys)).
- **Pydantic AI** can serve a web chat ([interfaces](https://pydantic.dev/docs/ai/overview/interfaces/)). It keeps budgets in memory, or in Redis or PostgreSQL so that several workers share them ([spend](https://pydantic.dev/docs/ai/harness/spend/)).
- **FastAPI** is a web framework. Its [features](https://fastapi.tiangolo.com/features/) page covers reading an API key from a request, not creating keys or limiting them.
- **Epigram** stores its data in SQLite and log files. It runs as one process per data directory, so budgets and limits are not shared between instances.

### Evals, traces and coding agents

- **LangChain:** [evals](https://docs.langchain.com/oss/python/langchain/test/evals), [Studio](https://docs.langchain.com/oss/python/langchain/studio) and [docs over MCP](https://docs.langchain.com/use-these-docs).
- **LiteLLM:** [evals](https://docs.litellm.ai/docs/proxy/lens/evals), [Admin UI](https://docs.litellm.ai/docs/proxy/ui) and [agent resources](https://docs.litellm.ai/docs/agent_resources).
- **Pydantic AI:** [evals](https://pydantic.dev/docs/ai/evals/evals/), [Logfire](https://pydantic.dev/docs/ai/integrations/logfire/) and the [coding agent skill](https://pydantic.dev/docs/ai/overview/coding-agent-skills/).
- **FastAPI:** a [skill](https://fastapi.tiangolo.com/) for coding agents.
- **Epigram:** [evals](../guides/prompts-evals-feedback.md), [Studio](../studio/introduction.md) and the [agent kit](../guides/build-with-an-ai-agent.md).

### Tools and document search

- **Epigram** saves each step of a run, so a run can wait for a person and go on after a restart. It has no document search yet. See [Tools and Agents](../guides/tools-and-agents.md).
- **LangChain:** [agents](https://docs.langchain.com/oss/python/langchain/agents) and [RAG](https://docs.langchain.com/oss/python/langchain/rag).
- **LiteLLM:** [agents in the SDK](https://docs.litellm.ai/docs/harness) and [vector stores](https://docs.litellm.ai/docs/completion/knowledgebase).
- **Pydantic AI:** [tools](https://pydantic.dev/docs/ai/tools-toolsets/tools/), [embeddings](https://pydantic.dev/docs/ai/guides/embeddings/) and a [RAG example](https://pydantic.dev/docs/ai/examples/data-analytics/rag/).

## What Epigram does not have yet

- **Document search.** It is planned next: see the [Roadmap](../contributing/roadmap.md).
- **Agent runs everywhere.** They work in `@chat` and `@generate` routes only, and not together with a schema. See [Current limits](../guides/tools-and-agents.md#current-limits).
- **A large list of integrations.** Epigram has adapters for Anthropic and OpenAI-compatible APIs, and a general adapter for other HTTP APIs.
- **A track record.** v0.1.0 is the first public release. The other four projects have been in use for longer.

## Related

- [Introduction](introduction.md)
- [Benchmarks](../contributing/benchmarks.md)
- [Roadmap](../contributing/roadmap.md)
