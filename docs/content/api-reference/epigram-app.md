# Epigram

The application object: epigram builds it from your `app/` folder, and you only touch it for code-based routes and lifecycle hooks.

## Overview

You do not create the app yourself. `epigram dev` and `epigram run` build a Starlette app from the conventions in `app/`, and uvicorn serves it. See [Project Structure](../getting-started/project-structure.md).

Use `Epigram` directly in code that builds the app itself, for example your own ASGI entry point or a test. Route and service files do not receive the app object.

| Name | Use it for |
|---|---|
| [`Epigram`](#epigram) | Building the app in code |
| [`add_route`](#addroute) | A route that does not fit a file |
| [`on_startup`, `on_shutdown`](#onstartup-and-onshutdown) | Work before the first and after the last request |
| [`asgi`](#asgi) | The Starlette app |
| [`startup`, `shutdown`, `readiness`](#startup-shutdown-and-readiness) | Running the lifecycle by hand |
| [Built-in endpoints](#built-in-endpoints) | Health checks, metrics and Studio |

## Epigram

Loads the configuration of a project.

```python
Epigram(
    root=".",
    *,
    profile=None,
    config=None,
)
```

```python
# main.py
from epigram import Epigram

app = Epigram(".", profile="prod")


@app.on_startup
async def warm_up() -> None:
    print("ready")


async def ping():
    return {"pong": True}


app.add_route("/ping", ping, methods=["GET"])
```

`app` is an ASGI app, so an ASGI server can run it as `main:app`.

| Name | Type | Default | Description |
|---|---|---|---|
| `root` | `str` or `Path` | `"."` | The project folder, with `epigram.toml` and `app/`. |
| `profile` | `str` | `None` | The configuration profile. `None` uses `EPIGRAM_PROFILE`, else `dev`. |
| `config` | `Config` | `None` | A configuration that is loaded already. `root` and `profile` are then not used. |

**Errors.** `ConfigError` when `epigram.toml` is not valid.

**The factory.** `epigram.app.create_app(root, profile)` makes the app that the CLI hands to uvicorn. The environment variable `EPIGRAM_ROOT` overrides its default root.

## add_route

Registers a handler in code, with the same dependency injection as route files.

```python
app.add_route(
    path,
    handler,
    methods,
)
```

| Name | Type | Default | Description |
|---|---|---|---|
| `path` | `str` | required | URL path, such as `/items/{id}`. |
| `handler` | function | required | The handler. With an AI decorator such as `@chat`, `methods` must be `["POST"]`. |
| `methods` | list of `str` | required | HTTP methods, such as `["GET", "POST"]`. |

**Errors.** `StartupError` when you call it after `asgi()` was first called.

## on_startup and on_shutdown

Hooks that run once when the app starts or stops.

```python
@app.on_startup
async def open_pool() -> None: ...

@app.on_shutdown
async def close_pool() -> None: ...
```

- A hook is sync or async and takes no arguments.
- Startup hooks run after services start. Shutdown hooks run before services stop.
- Set them before `asgi()` is first called.

To set up one service, use `startup()` and `shutdown()` on its `@service` class instead. See [Services and Dependency Injection](../guides/services.md).

## asgi

Returns the Starlette app, and builds it on the first call.

```python
app.asgi() -> Starlette
```

**Errors.** `StartupError` for a problem in the project's files, such as two routes with the same path.

## startup, shutdown and readiness

Run the lifecycle by hand. `epigram.testing` uses them.

| Method | Description |
|---|---|
| `await app.startup()` | Steps 3 to 5 of the [lifecycle](#lifecycle). |
| `await app.shutdown()` | Step 7: drain, then stop. |
| `await app.readiness()` | Returns the reasons the app is not ready, as a list of `str`. Empty when ready. |

## Lifecycle

1. **Load configuration.** Read `epigram.toml`, then apply the active profile and environment overrides. Provider secrets are read from the environment variables named in the file.
2. **Discover.** Walk `app/routes/`, `app/services/` and the other convention folders, and resolve every dependency. A conflict or an unresolved parameter stops startup with an error that names the file.
3. **Open storage.** Open the SQLite database, run numbered migrations, and open the event log in `[storage] path`. In the `dev` profile, create the dev admin key if there is no admin key.
4. **Start engines.** Load local models and start their scheduler threads.
5. **Start services.** Call `startup()` on each singleton service, start the job runner, continue agent runs that a restart cut off, then run the `on_startup` hooks. `epigram run` and `epigram dev` then take everything loaded so far out of Python's garbage collection (`gc.freeze`), so that a collection under load is short. An app that another program or a test runs leaves the garbage collector alone.
6. **Serve.** Requests flow through the pipeline in [Request Lifecycle](../architecture/request-lifecycle.md).
7. **Drain.** Stop accepting requests, and let open streams and running jobs finish for up to `drain_seconds`. A tool that is changing data then gets up to `drain_seconds` too. Then run the `on_shutdown` hooks, call `shutdown()` on services, close the models and flush the event log.

A model that fails to load does not stop the app. `/readyz` then reports it.

## Built-in endpoints

| Endpoint | Auth | Description |
|---|---|---|
| `/healthz` | public | The process is up. Returns `{"status": "ok"}`. Use it for a container liveness probe. |
| `/readyz` | public | Storage is writable and the primary model of every AI route is loaded. Returns 503 with `reasons` otherwise. Use it for a readiness probe. |
| `/metrics` | `admin` scope | Metrics in Prometheus text format. |
| `/_epigram` | none, this machine only | [epigram Studio](../studio/introduction.md): the page and its `/_epigram/api/*` JSON endpoints. |
| `/openapi.json` | none, this machine only | The [OpenAPI document](openapi.md#openapijson) of the app. |

**This machine only.** `/_epigram` and `/openapi.json` exist in the `dev` profile, for clients on this machine that do not come through a reverse proxy. Everyone else gets `404`.

**Jobs, feedback and agent runs** have endpoints too, with an API key: `POST /jobs/{name}`, `GET /jobs/{id}` and `POST /jobs/{id}/cancel` for [jobs](../guides/jobs-and-batch.md), `POST /feedback/{request_id}` for [feedback](../guides/prompts-evals-feedback.md#collect-feedback), and `GET /runs/{id}`, `POST /runs/{id}/approve` and `POST /runs/{id}/reject` for [agent runs](errors-and-http.md#agent-runs).

**Reserved paths.** All paths above, and everything under `/_epigram`, `/jobs`, `/feedback` and `/runs`. A route of yours on one of them is refused at startup.

[`epigram doctor`](cli.md#epigram-doctor) checks the same conditions as `/readyz` from the command line.

## version

`epigram.version()` returns the installed epigram version as a `str`.

## Notes

- epigram runs as a single process per instance. Rate limits and budgets live in the process, so several replicas multiply them.
- AI routes (`@chat`, `@generate`, `@embed`, `@predict`) run the full pipeline: auth, rate limit, budget, routing, accounting and logging.
- Errors use one JSON shape, see [Errors and HTTP](errors-and-http.md).

## Related

- [File-based Routing](../guides/routing.md)
- [Route Decorators](decorators.md)
- [epigram.toml](configuration.md)
