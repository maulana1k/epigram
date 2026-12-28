# Tools and Agents

How to let a model call your functions, with limits on steps, time and cost, and a person's approval before anything changes.

A **tool** is a function in your app that the model may ask for, for example to look up an order. An **agent run** lets the model use tools until it has an answer.

| You write | Epigram does |
|---|---|
| A function in `app/tools/`, marked `@tool` | Finds it, describes it to the model, checks the arguments and runs it |
| `ctx.model.run(...)` in a route | Repeats model call and tools until there is an answer, and saves each step |
| A screen or script where a person approves | Holds every call that changes data until a person decides |

You need a model that can call tools. The adapters for Anthropic, for OpenAI-compatible APIs and for local GGUF models all send tools. Whether a model uses them well depends on the model.

## 1. Write the logic

Tools stay small when the work is in a [service](services.md). This one keeps its data in memory, so that you can try it:

```python
# app/services/orders.py
from epigram import service


@service
class Orders:
    def __init__(self) -> None:
        self.rows = {("acme", "1042"): {"status": "late", "total_usd": 25}}

    async def find(self, tenant: str, order_id: str) -> dict | None:
        return self.rows.get((tenant, order_id))

    async def refund(self, tenant: str, order_id: str) -> bool:
        row = self.rows.get((tenant, order_id))
        if row is None or row["status"] == "refunded":
            return False
        row["status"] = "refunded"
        return True
```

`refund` does nothing the second time. Write every change like that: see [After a crash](#after-a-crash).

## 2. Write the tools

```python
# app/tools/orders.py
from typing import Annotated

from app.services.orders import Orders
from epigram import Context, tool
from pydantic import Field

OrderId = Annotated[str, Field(description="The order number, for example 1042")]


@tool(writes=False, timeout="5s")
async def find_order(order_id: OrderId, ctx: Context, orders: Orders) -> dict:
    """Look up one order. Use it when the user asks where an order is or what it cost."""
    row = await orders.find(ctx.tenant.name, order_id)
    return row or {"error": "no order with this number"}


@tool(writes=True)
async def refund_order(order_id: OrderId, ctx: Context, orders: Orders) -> str:
    """Refund one order in full. Use it only when the user asks for a refund."""
    done = await orders.refund(ctx.tenant.name, order_id)
    return "refunded" if done else "not refunded: unknown order, or refunded before"
```

| Part | What it means |
|---|---|
| `writes` | Required. `True` when the tool changes data or sends something out: each call then waits for a person. `False` when it only reads |
| `timeout` | The longest one call may take, such as `"5s"` or `"2m"`. Default `"10s"` |
| Function name | The name the model sees |
| Docstring | Required. The model reads it to decide when to use the tool |
| `order_id` | The model fills it in. Every such parameter needs a type |
| `ctx`, `orders` | Injected as in a route handler, and hidden from the model |
| Return value | A string goes to the model as it is. Anything else is sent as JSON |

`epigram generate tool find-order` writes a starting file. `epigram check` reports a mistake in a tool file as [F215](../api-reference/diagnostics.md#f215). All rules are in [`@tool`](../api-reference/decorators.md#tool).

> **Warning:** Check in the tool that the caller may touch the object, as `ctx.tenant` does above. The model chooses `order_id`, and the text it read can influence that choice.

## 3. Run the agent

```python
# app/routes/support.py
from epigram import Chat, Context, chat, stream


@chat(model="fast")
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.run(
        req.messages,
        tools=["find_order", "refund_order"],
        max_steps=5,
        max_cost_usd=0.05,
        system="You help customers with their orders.",
    )
```

Return the run from the handler. It streams like `ctx.model.stream`.

`tools` is the full list of what this run may use. A tool that is not named does not exist for the model. Give each route the shortest list it needs.

## 4. Call the route

Create a key for the app:

```bash
epigram keys create --tenant acme
```

Then ask for something that only reads:

```bash
curl -iN http://127.0.0.1:3000/support \
  -H "Authorization: Bearer <app-key>" \
  -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "Where is order 1042?"}]}'
```

```text
HTTP/1.1 200 OK
x-epigram-run-id: <run-id>

event: tool
data: {"id":"<call-id>","tool":"find_order","status":"started"}

event: tool
data: {"id":"<call-id>","tool":"find_order","status":"done"}

event: delta
data: {"text":"Order 1042 is late."}

event: done
data: {"finish_reason":"stop","usage":{...},"cost_usd":0.00005,"request_id":"<request-id>","run":{"id":"<run-id>","state":"completed","reason":null,"calls":[]}}
```

The header `X-Epigram-Run-Id` has the id of the run, before any text arrives. The run is saved by then, so you can keep the id in case the connection breaks. The headers themselves leave once the first event is ready, not when the request arrives. An error after the run was saved has the header too.

The header and `run` are there only when the handler returns the run itself, as above.

The `tool` events show progress. They never hold arguments or results. With `"stream": false` you get one JSON body with the same `run` object.

> **Note:** Always read `run.state`. `finish_reason` is `stop` also when the run waits for approval or reached a limit, and `text` can then be empty.

## Approve a change

Ask for a refund, and the model asks for `refund_order`. The tool does not run. The request ends with:

```json
"run": {
  "id": "<run-id>",
  "state": "waiting_approval",
  "reason": null,
  "calls": [
    {"id": "<call-id>", "tool": "refund_order", "arguments": {"order_id": "1042"}, "status": "waiting"}
  ]
}
```

Save the run id. It is also in the header `X-Epigram-Run-Id`, and there is no endpoint that lists runs.

### 1. Create a key that may approve

```bash
epigram keys create --tenant acme --scope approve
```

A key with the `approve` scope reads runs and decides on calls. Your AI routes refuse it with 403.

| Key | May approve or reject? |
|---|---|
| `approve` scope, same tenant | Yes |
| `admin` scope, same tenant | Yes |
| `api` scope | No, 403 `forbidden` |
| The key that started the run, also an `admin` key | No, 403 `forbidden` |
| A key of another tenant | No, 404 `not_found` |

Keep the approve key on your server, behind a login of your own. Epigram sees which key decided, not which person.

### 2. Show the call to a person

```bash
curl http://127.0.0.1:3000/runs/<run-id> \
  -H "Authorization: Bearer <approve-key>"
```

The answer has `state` and `calls`, with the exact arguments the tool will get. Any key of the tenant can read it. Keep the `status` of the call that you show: the decision needs it.

### 3. Send the decision

```bash
curl -X POST http://127.0.0.1:3000/runs/<run-id>/approve \
  -H "Authorization: Bearer <approve-key>" \
  -H "Content-Type: application/json" \
  -d '{"call_id": "<call-id>", "status": "waiting"}'
```

`status` is the status of the call that the person saw: `waiting` or `unknown`. If the call has another status by now, the answer is 409 `run_conflict` and nothing runs. Read the run again, and let the person look again. Never fill in the new status for them: a call that became `unknown` may have happened already.

Use `/reject` in place of `/approve` to refuse. Each call is decided once and by itself. A second decision on the same call is 409 `run_conflict`.

| Decision | What happens |
|---|---|
| Approve | The tool runs once, and the model gets its result |
| Reject | The tool does not run. The model is told that a person rejected the call |

### 4. Read the answer

After the last open call is decided, the run goes on in the server. The approve request does not wait for it. Ask for the run until `state` is no longer `running`:

```bash
curl http://127.0.0.1:3000/runs/<run-id> \
  -H "Authorization: Bearer <app-key>"
```

```json
{"run_id": "<run-id>", "state": "completed", "reason": null, "text": "Your refund is done.", "calls": [],
 "steps": 2, "cost_usd": 0.00005, "created_at": "...", "updated_at": "...", "finished_at": "..."}
```

A run can stop for approval more than once.

What `text` holds depends on `[storage] log_prompts`:

| `log_prompts` | `text` of a completed run |
|---|---|
| `"redacted"` (default) | The answer, with personal data replaced by placeholders such as `<EMAIL>` |
| `"full"` | The answer |
| `"off"` | The answer of a run that ended after its request, as long as the same server process runs. After a restart it is `null`. When the first request already got the answer, it is `null` at once |

> **Warning:** With `"off"`, read the answer soon after the approval. The server keeps it in memory only, and a restart loses it for good.

### When nobody answers

A run that waits for approval ends after 24 hours. Its state is then `expired` and the tool does not run. A decision after that is 409 `run_conflict`.

## States of a run

| State | Meaning | What to do |
|---|---|---|
| `running` | The model or a tool is working | Ask again later |
| `waiting_approval` | A call that changes data waits | Approve or reject it |
| `needs_review` | A change was cut off and may have happened | Look, then [decide](#after-a-crash) |
| `completed` | There is an answer in `text` | Show it |
| `stopped` | A limit was reached, or the request was cut off | See `reason` |
| `failed` | An error ended the run | See `reason` |
| `expired` | Nobody decided in 24 hours | Start again |

| `reason` | Meaning |
|---|---|
| `max_steps`, `max_cost_usd` | The run reached this limit |
| `interrupted` | The client left, or the request timed out |
| `approval_expired` | The 24 hours were over |
| `key_revoked` | The key that started the run was revoked before the run went on |
| `route_removed` | The route or its model no longer exists |
| An [error code](../api-reference/errors-and-http.md#error-codes) | That error ended the run, for example `budget_exceeded` |

## Limits

| Limit | Where to set it | What happens at the limit |
|---|---|---|
| Steps | `max_steps`, default 8 | The run is `stopped`. One model call is one step |
| Cost of a run | `max_cost_usd`, no default | The run is `stopped` before the next step |
| Time of one tool call | `timeout` of `@tool`, default `"10s"` | A read fails and the model is told. A change becomes `needs_review` |
| Time of the request | [`request_timeout_s`](../api-reference/configuration.md#policy) | The request ends with `request_timeout`, and the run is `stopped` |
| Budgets of the key | [`[limits.<profile>]`](../api-reference/configuration.md#limitsprofile) | The run is `failed` with `budget_exceeded` |

- **Cost can pass `max_cost_usd` by one step**, because it is checked between steps.
- **The last step may use tools without an answer.** With `max_steps=1` the model asks for a tool, the tool runs, and the run stops.
- **`max_tokens` holds for each step**, not for the whole run.
- **After an approval** the request timeout and the token rate limit no longer apply. The budget does, and the key that started the run pays.

## When a tool fails

| What happens | What the model is told |
|---|---|
| The arguments do not match the types | Which field is wrong. The tool does not run, and no person is asked |
| The model asks for a tool that is not in the list | That there is no such tool |
| The tool raises an exception | The type of the exception, never its message. For a change, also that something may have changed |
| A read takes too long | That it took too long |

The run goes on, so the model can try again. To give the model a reason it can use, return it, as `find_order` does.

When the model asks for several tools at once, reads run side by side, up to 8 at a time. Changes run one after the other, in the order the model gave.

## After a crash

Epigram saves each step before it runs a tool. After a restart it continues the runs that were `running`:

- **A read** may run again.
- **A change that had not started** runs once, if it was approved.
- **A change that had started** is never repeated automatically. Nobody knows whether it happened, so the run becomes `needs_review`.

The same happens when a change takes longer than its `timeout`.

A person decides on a `needs_review` run with the same two endpoints:

1. Read the run with `GET /runs/{id}`. The call has the status `unknown`.
2. Look in the other system, for example at your payment provider. Did the change happen?
3. Send the decision, with that status:

```bash
curl -X POST http://127.0.0.1:3000/runs/<run-id>/reject \
  -H "Authorization: Bearer <approve-key>" \
  -H "Content-Type: application/json" \
  -d '{"call_id": "<call-id>", "status": "unknown"}'
```

| Decision | What happens |
|---|---|
| Approve | The tool runs **again** |
| Reject | It does not run again. The model is told that the change may or may not have happened |

A run in `needs_review` does not end by itself after 24 hours.

> **Warning:** Approve can make the change twice. Make tools that change data safe to repeat, for example with an idempotency key of your payment provider.

On a normal shutdown, a change that is running gets `[server] drain_seconds` to finish.

## What is recorded

| Where | What |
|---|---|
| Run in `metadata.db` | The conversation, the arguments and results of all tools, each decision and the key that made it. **Plain text while the run is open.** Then as `log_prompts` says |
| [Trace](observability.md#traces) | One `epigram.tool` span per tool that ran, with its name and outcome. No arguments, no results |
| Request log | The request as usual. What happens after an approval is a record of its own, with the method `RUN` and the run id as `request_id` |

A run that is `running`, `waiting_approval` or `needs_review` keeps all of its text, whatever `[storage] log_prompts` says, because it needs it to go on. In the moment it ends, also when it expires, the setting applies to the messages, the arguments, the results and the answer:

| `log_prompts` | Text of a run that ended |
|---|---|
| `"off"` | Deleted |
| `"redacted"` (default) | Personal data is masked, as in the request log |
| `"full"` | Kept |

The state, the times, the names of the tools, the counts and the cost always stay. A run is deleted `log_retention_days` after it finished, or with [`epigram purge`](../api-reference/cli.md#epigram-purge). A run that waits for a review is kept until somebody decides.

## Stay safe

Text that a model reads can steer it, and a tool result is such text. Epigram labels every tool result as data and checks it as [`[guard] untrusted`](guardrails.md#untrusted-text) says. This makes simple attacks less likely to work. It does not stop prompt injection.

- Set `writes=True` for everything that changes data, spends money or sends a message. Epigram cannot see that a tool with `writes=False` changes something.
- Check permissions in the tool, not in the prompt.
- Return only the fields the model needs. Results go to the model's provider.
- Show the person who approves the real arguments, not the model's summary.

## Test a tool

`@tool` leaves the function as it is, so a test can call it:

```python
# tests/test_orders.py
from types import SimpleNamespace

import pytest

from app.services.orders import Orders
from app.tools.orders import find_order

pytestmark = pytest.mark.anyio


async def test_find_order():
    ctx = SimpleNamespace(tenant=SimpleNamespace(name="acme"))
    assert (await find_order("1042", ctx, Orders()))["status"] == "late"
```

## Current limits

`ctx.model.run` is refused in these places:

| Where | Why |
|---|---|
| A route with an output `schema`, a custom output guard or moderation that blocks | The whole answer is checked before it is sent |
| A route with `unsafe_public` | A run belongs to a key |
| Anything but `@chat` and `@generate`: plain, `@embed` and `@predict` routes, and jobs | Runs start in these two route types only |

The refusal comes when the route is called, not at startup: the client gets `internal` (500), and the server log names the reason. So call a new agent route once in a test.

Also:

- **Approval has no opt-out.** Every call of a tool with `writes=True` waits for a person.
- **No list, cancel or notification.** You cannot list runs, cancel one, or get a webhook when one waits.
- **No answer from the cache.** `@cache` does not store the answer of a run.
- **No scripted tool calls in tests.** `mock_model` has no public way yet to make the model ask for a tool.
- **One process.** Runs live in the data directory of one server.

> **Planned:** Document search (RAG) and the semantic cache are not built yet. See [Roadmap](../contributing/roadmap.md).

## Related

- [`@tool`](../api-reference/decorators.md#tool)
- [`run`](../api-reference/model.md#run)
- [Agent runs over HTTP](../api-reference/errors-and-http.md#agent-runs)
- [Security](security.md)
- [Services and Dependency Injection](services.md)
