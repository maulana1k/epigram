# File-based Routing

Every file under `app/routes/` is a route: the file path is the URL, and functions named after HTTP methods are the handlers.

You add a file and the route exists. There is no registration code. It works like the Next.js file router.

## Add a route

This file serves `GET /orders/42` and `DELETE /orders/42`:

```python
# app/routes/orders/[order_id].py
from epigram import Context


async def get(order_id: int, ctx: Context) -> dict:
    return {"id": order_id, "tenant": ctx.tenant.id}


async def delete(order_id: int, ctx: Context) -> dict:
    return {"deleted": order_id}
```

List the routes to see that Epigram found it. This needs no server:

```bash
epigram routes
```

```text
METHOD  PATH                KIND   MODEL  FILE                             HANDLER
------  ------------------  -----  -----  -------------------------------  -------
POST    /chat               chat   fast   app/routes/chat.py               post
POST    /escalate           plain  -      app/routes/escalate.py           post
DELETE  /orders/{order_id}  plain  -      app/routes/orders/[order_id].py  delete
GET     /orders/{order_id}  plain  -      app/routes/orders/[order_id].py  get
```

Then call it while `epigram dev` runs:

```bash
curl http://127.0.0.1:3000/orders/42 -H "Authorization: Bearer $(cat epigram-data/dev-key.txt)"
```

```text
{"id":42,"tenant":"<tenant-id>"}
```

> **Note:** `epigram dev` reloads when you add, change or delete a file, so a new route works a moment after you save it.

`epigram generate route` writes a starting file: `epigram generate route chat/support` for a chat route, `epigram generate route "orders/[order_id]" --kind plain` for a plain one.

## From file to URL

| File in `app/routes/` | URL |
|---|---|
| `index.py` | `/` |
| `chat.py` | `/chat` |
| `chat/index.py` | `/chat` |
| `chat/support.py` | `/chat/support` |
| `orders/[order_id].py` | `/orders/{order_id}` |
| `_helpers.py` | none, because of the underscore |

- Use `chat.py` or `chat/index.py`, not both.
- A file or folder that starts with an underscore is not a route. Keep shared helpers there. Route files import them as `from ._helpers import fmt` or `from app.routes._helpers import fmt`; either way the helper runs once.
- A route file that is a symlink to a place outside `app/routes/` is skipped.

## Handlers

An async function named `get`, `post`, `put`, `patch` or `delete` handles that HTTP method. Other functions in the file are ordinary helpers.

A plain handler returns a value that is sent as JSON. It gets what it needs by type hint: the request context, a body, a service. See [Services and Dependency Injection](services.md).

A handler with `@chat`, `@generate`, `@embed` or `@predict` is an AI route. It must be named `post`. See [Routes and Streaming](routes-and-streaming.md).

Plain routes and AI routes both need an API key, and have rate limits and a request log.

## Path parameters

A file or folder name in square brackets is a path parameter. The handler takes a parameter with the same name, typed `str` or `int`. Without a type it is a `str`.

- Every handler of the file must take every parameter of its path. If one is missing, startup fails with [F203](../api-reference/diagnostics.md#f203).
- `int` accepts digits with an optional minus sign. Any other value gets a 422:

```text
{"error":{"code":"invalid_request","message":"path parameter 'order_id' must be int","request_id":"<request-id>"}}
```

## When a route is wrong

A wrong route stops the app at startup, and the message names the file. Find it earlier with these two commands:

| Mistake | Found by | Message |
|---|---|---|
| Two files for one method and path | `epigram check` | `duplicate route POST /chat` ([F204](../api-reference/diagnostics.md#f204)) |
| An AI route not named `post` | `epigram check` | `AI route 'ask' (chat) must be named 'post'` ([F202](../api-reference/diagnostics.md#f202)) |
| A handler parameter Epigram cannot fill | `epigram check` | `parameter 'q' cannot be resolved` ([F301](../api-reference/diagnostics.md#f301)) |
| A reserved path | `epigram check` | F204, `route /healthz is reserved for a built-in endpoint` |

These paths are reserved: `/healthz`, `/readyz`, `/metrics`, `/openapi.json`, and `/_epigram`, `/jobs`, `/feedback` and `/runs` with everything below them.

## Register a route in code

When a file does not fit, register the handler yourself:

```python
app.add_route("/legacy/ping", ping_handler, methods=["GET"])
```

`app` is the application object, `epigram.Epigram`. Route files do not receive it, so this is for code that builds the app itself, before the app starts. See [Epigram](../api-reference/epigram-app.md). A call like this under `app/` is recorded as [owned code](owned-code.md).

## Related

- [Routes and Streaming](routes-and-streaming.md)
- [Route Decorators](../api-reference/decorators.md)
- [Project Structure](../getting-started/project-structure.md)
