# Quickstart

Create a project, get a first answer from it, then add your own logic, tests and a real model.

**You need:** the `epigram` command ([Installation](installation.md)), `curl` and two terminals. You do not need a provider key: a new project starts with a mock model that always answers "Hello from mock".

**At the end:** a streaming chat endpoint that looks up help articles before it answers, with passing tests and an API key for a client. The first answer comes in step 3.

## 1. Create a project

`epigram new` asks which AI coding agent you use. Press Enter to accept the suggestion, or type `none`.

```bash
epigram new my-ai-app
cd my-ai-app
```

```text
Created chat project in my-ai-app

Next steps:
  cd my-ai-app
  epigram dev
  epigram test
```

[Project Structure](project-structure.md) explains every file.

## 2. Start the dev server

```bash
epigram dev
```

```text
epigram dev: profile dev, http://127.0.0.1:3000
INFO:     Uvicorn running on http://127.0.0.1:3000 (Press CTRL+C to quit)
INFO:     Waiting for application startup.
Dev admin key: <dev-admin-key>
INFO:     Application startup complete.
```

Leave it running. The first start creates an admin key for you, prints it once and saves it in `epigram-data/dev-key.txt`. If port 3000 is in use, start with `epigram dev --port 3100` and use that port below.

## 3. Get your first answer

Open a second terminal in `my-ai-app` (activate the virtual environment there too) and call the endpoint:

```bash
curl -N http://127.0.0.1:3000/chat \
  -H "Authorization: Bearer $(cat epigram-data/dev-key.txt)" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "Say hello"}]}'
```

```text
event: delta
data: {"text":"Hello"}

event: delta
data: {"text":" from"}

event: delta
data: {"text":" mock"}

event: done
data: {"finish_reason":"stop","usage":{"tokens_in":3,"tokens_out":3,"tokens_cached":0,"estimated":false},"cost_usd":0.0,"request_id":"<request-id>"}
```

The answer comes in pieces, as server-sent events. `-N` tells curl to show each piece at once. An answer with the code `unauthorized` means that the key is missing: run the command inside `my-ai-app`.

This file serves the endpoint. Its path is the URL, and the name of the function is the HTTP method:

```python
# app/routes/chat.py
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    """POST /chat: streams the model's reply as server-sent events. Send `"stream": false` for one JSON body."""
    return ctx.model.stream(req.messages)
```

> **Tip:** Open `http://127.0.0.1:3000/_epigram` in a browser to see the request you just made. This is [epigram Studio](../studio/introduction.md), a local dashboard with a playground, keys, costs and logs.

## 4. Add a service

Shared logic goes in a service. Create this file:

```python
# app/services/kb.py
from epigram import service

ARTICLES = {
    "refund": "Refunds take 5 working days.",
    "shipping": "Orders ship within 2 days.",
}


@service
class KnowledgeBase:
    async def search(self, q: str) -> list[str]:
        words = q.lower()
        return [text for topic, text in ARTICLES.items() if topic in words]
```

Nothing changes yet, because no route uses it.

## 5. Use it in the route

Replace the route file. The new parameter `kb: KnowledgeBase` is all it takes to receive the service:

```python
# app/routes/chat.py
from app.services.kb import KnowledgeBase
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context, kb: KnowledgeBase) -> stream[str]:
    articles = await kb.search(req.last_user_text)
    if not articles:
        return ctx.model.stream(req.messages)
    docs = await ctx.untrusted(articles, source="kb")
    return ctx.model.stream([*req.messages[:-1], docs, req.messages[-1]], system="Answer from the documents.")
```

When you save, the first terminal shows the reload:

```text
WARNING:  StatReload detected changes in 'app/routes/chat.py'. Reloading...
```

`ctx.untrusted` labels text that you did not write as data for the model. See [Untrusted text](../guides/guardrails.md#untrusted-text).

Now ask about a refund. `"stream": false` gives one JSON answer:

```bash
curl http://127.0.0.1:3000/chat \
  -H "Authorization: Bearer $(cat epigram-data/dev-key.txt)" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "How long does a refund take?"}], "stream": false}'
```

```text
{"text":"Hello from mock","finish_reason":"stop","usage":{"tokens_in":126,"tokens_out":3,"tokens_cached":0,"estimated":false},"model":"fast","cost_usd":0.0,"request_id":"<request-id>"}
```

The mock model still says the same words. The proof is in `tokens_in`: 126 instead of a handful, because the article went to the model with the question. A real model (step 8) answers from it.

## 6. Test and check

Add a test for the service:

```python
# tests/test_kb.py
import pytest
from app.services.kb import KnowledgeBase

pytestmark = pytest.mark.anyio


async def test_search_finds_the_refund_article():
    assert await KnowledgeBase().search("Where is my refund?") == ["Refunds take 5 working days."]
```

Run all tests:

```bash
epigram test
```

```text
collected 6 items

tests/test_chat.py ..                                                    [ 33%]
tests/test_escalate.py ...                                               [ 83%]
tests/test_kb.py .                                                       [100%]

============================== 6 passed in 0.14s ===============================
```

Tests run without a server, without a network and with a temporary data folder. A test that calls a hosted model by mistake fails with F606 instead of spending money.

Then check the project:

```bash
epigram check
```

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

`epigram check` finds mistakes in your settings, routes and code before the app runs. Run it after every change. See [epigram check](../guides/epigram-check.md).

## 7. Create a key for a client

The dev key is an admin key, for you only. Give each client a key of its own:

```bash
epigram keys create --tenant acme --limits default
```

```text
Created key for tenant "acme" (scope: api, limits: default)
Key id: <key-id>
Key: <api-key>
Store it now. It cannot be shown again.
```

The client sends the key as `Authorization: Bearer <api-key>`. Epigram stores only a SHA-256 hash of it. `--limits default` applies the `[limits.default]` table of `epigram.toml`. See [Security](../guides/security.md#api-keys-and-tenants).

That is the whole loop: a route, a service, a test, a check, a key. The steps below are optional and work in any order.

## 8. Use a real model

In `epigram.toml`, replace the `[models.fast]` table with one for your provider. For an OpenAI model:

```toml
[providers.openai]
api_key_env = "OPENAI_API_KEY"

[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0
```

Use a model your provider offers for `<model-id>`, and its prices in USD per million tokens. Budgets and costs are only right with your real prices, because Epigram ships no price table.

The file names the environment variable, never the key itself. Stop the server with Ctrl+C, set the key and check:

```bash
export OPENAI_API_KEY="<your-provider-key>"
epigram doctor
epigram dev
```

`epigram doctor` reports a missing variable. Then send the refund question from step 5 again. This call goes to the provider and costs money.

- The template also has commented examples for Anthropic and for a local GGUF file.
- To run a model on your machine, with no key, see [Local Models](../guides/local-models.md).
- To switch to a second model when the first one fails, see [Models and Fallback](../guides/models-and-fallback.md).

## 9. Mask personal data and cache answers

Some guards run on every AI route by default. You add more, and an exact response cache, under the route decorator. For example on the route from step 3:

```python
# app/routes/chat.py
from epigram import Chat, Context, cache, chat, guard, stream


@chat(model="fast")
@guard.input(pii="mask", max_chars=8000)  # masks personal data before the handler sees it
@cache(ttl="1h")  # the same request gets the stored answer
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
```

See [Guardrails](../guides/guardrails.md) and [Caching](../guides/caching.md).

## 10. Run it for production

Stop the dev server first. Only one server can use an `epigram-data/` folder at a time.

```bash
epigram run
```

```text
epigram run: profile prod, http://127.0.0.1:8000
```

`epigram run` uses the `prod` profile: port 8000, no reload, no Studio, and open streams may finish when you stop it. The client key from step 7 works here too.

> **Warning:** Do not take your development `epigram-data/` folder to production. It holds test data and logs. The admin key that `epigram dev` made is refused there, but keys you created yourself still work.

[Deploy to your server](../guides/deploy.md) puts the app on your own Linux server. [Installation](installation.md#run-your-app-with-docker) shows how to run it with Docker.

## Next steps

- [File-based Routing](../guides/routing.md): add more endpoints.
- [Build with an AI agent](../guides/build-with-an-ai-agent.md): let a coding agent write the next route.
- [Prompts, Evals and Feedback](../guides/prompts-evals-feedback.md): version your prompts and measure answers.
- [CLI](../api-reference/cli.md): every command.
- [Build a support assistant](../walkthroughs/support-assistant.md): a longer project, from an empty folder to a build you can deploy.
- `examples/support-bot/` in the repository: a similar small app.
