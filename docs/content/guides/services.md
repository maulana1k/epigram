# Services and Dependency Injection

Put shared logic in `app/services/` as `@service` classes, and receive them in a route by type hint.

Dependency injection means that a function names what it needs and the framework supplies it. Providers in NestJS and beans in Spring Boot are the same idea.

## A service and a route that uses it

```python
# app/services/articles.py
from epigram import service


@service
class Articles:
    async def search(self, q: str) -> list[str]:
        articles = ["Refunds take 5 working days.", "Orders ship within 2 days."]
        return [a for a in articles if q.lower() in a.lower()]
```

```python
# app/routes/articles.py
from app.services.articles import Articles
from pydantic import BaseModel


class Search(BaseModel):
    q: str


async def post(req: Search, articles: Articles) -> dict:
    return {"articles": await articles.search(req.q)}
```

The type hint `articles: Articles` is the only connection between the two. Epigram finds every `@service` class under `app/services/` at startup, so you do not register it.

```bash
curl http://127.0.0.1:3000/articles \
  -H "Authorization: Bearer $(cat epigram-data/dev-key.txt)" \
  -H "Content-Type: application/json" \
  -d '{"q": "refunds"}'
```

```text
{"articles":["Refunds take 5 working days."]}
```

`epigram generate service Articles` writes a starting file.

## Read settings and open connections

A service takes what it needs in its constructor, and may have a `startup` and a `shutdown` method:

```python
# app/services/articles.py
from epigram import Config, service


@service
class Articles:
    def __init__(self, config: Config):
        self.max_results = config.app["max_results"]
        self.articles: list[str] = []

    async def startup(self) -> None:
        self.articles = ["Refunds take 5 working days.", "Orders ship within 2 days."]  # load or connect here

    async def shutdown(self) -> None:
        self.articles.clear()  # close connections here

    async def search(self, q: str) -> list[str]:
        return [a for a in self.articles if q.lower() in a.lower()][: self.max_results]
```

The setting comes from the `[app]` table of `epigram.toml`, which is yours to fill:

```toml
[app]
max_results = 2
```

## What a parameter can receive

Epigram looks at each parameter at startup. The first line that matches decides what it gets:

| Type hint | Receives | In a handler | In a service constructor |
|---|---|---|---|
| `Context` | The [request context](../api-reference/context.md) | Yes | Request scope only |
| `Chat`, `Generate`, `EmbedRequest` or a Pydantic model | The parsed JSON body | Yes, one | No |
| A `@service` class | Its instance | Yes | Yes |
| A port from `app/ports/` | The adapter chosen in `epigram.toml` | Yes | Yes |
| `Config` | The loaded configuration | Yes | Yes |
| `str` or `int`, named like a path segment | That part of the URL | Yes | No |

Job handlers do not receive services yet, see [Use a service in a job](jobs-and-batch.md#use-a-service-in-a-job). Ports are explained in [Hexagonal Layout](architecture-hexagonal.md). `*args` and `**kwargs` are not allowed.

## Scopes

| Scope | Instances | Use it for |
|---|---|---|
| `@service` (singleton) | One for the whole process | Connections, caches, loaded data |
| `@service(scope="request")` | A new one for every request | State of one request, such as a unit of work |

A singleton cannot depend on a request-scoped service, because it lives longer. Only request-scoped services may take `Context`.

## Startup and shutdown

| Method | Singleton | Request scope |
|---|---|---|
| `startup()` | Once, before the server accepts traffic | When the request creates the service |
| `shutdown()` | When the server stops, within `drain_seconds` | After the response is finished |

Both methods are optional and async. A service starts after the services it depends on. If a constructor or `startup()` of a singleton fails, the app does not start. The error names the class and the file, and the services that had started are shut down.

## When something is wrong

`epigram check` finds wiring mistakes without starting the server:

| Mistake | Code |
|---|---|
| A parameter that nothing in the table above matches | [F301](../api-reference/diagnostics.md#f301) |
| Two services that need each other | [F302](../api-reference/diagnostics.md#f302) |
| A singleton that depends on a request-scoped service | [F303](../api-reference/diagnostics.md#f303) |

For example:

```text
app/services/a.py: error F303: <project>/app/services/a.py: singleton Uses cannot depend on request-scoped Unit
```

It does not run your constructors or `startup()`. The tests do, because the `client` fixture starts the whole app.

A subclass of a service is not a service. Put `@service` on it too.

## Related

- [File-based Routing](routing.md)
- [Hexagonal Layout](architecture-hexagonal.md), for payments, email and other external systems
- [Configuration and Profiles](configuration.md)
