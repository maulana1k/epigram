---
name: epigram-route
description: Add or change an HTTP route in an epigram app, either a plain JSON handler or an AI route decorated with @chat, @generate or @embed under app/routes/. Use when the user asks for a new endpoint, a path parameter, a request body type or a change to an existing handler.
---

# Add or change a route

1. See what exists: `epigram routes` (or the `epigram_routes` MCP tool).
2. Pick the file. The file path is the URL path: `app/routes/orders/[order_id].py` serves `/orders/{order_id}`,
   `index.py` serves its folder, and a file whose name starts with `_` is a helper, not a route.
3. Use the generator first. Preview with `epigram generate route <path> --dry-run` or the `epigram_generate` MCP tool
   (dry run is its default); `epigram generate route --help` lists the route kinds. Then write it without the dry run.
4. Write the handler as a module-level `async def` named after the HTTP method (`get`, `post`, `put`, `patch`,
   `delete`). An AI route is the decorated `post` function. Handlers receive what they need by type hint: the request
   body as a typed model, `ctx: Context`, services, and path parameters by name.
5. Decorator options and request types: `epigram api chat` (or `generate`, `embed`). Unknown options are F402.
6. The model in the decorator is an alias declared in `epigram.toml` (F403 otherwise). To add one, use the
   `epigram-model` skill.
7. Add a test in `tests/` that calls the route through the `client` fixture from `epigram.testing`; script AI replies
   with `mock_model`. An AI route without a test is F503. `epigram docs search "testing"` shows the fixtures.
8. Cache repeated answers with `@cache(ttl="1h")` on a `@chat`, `@generate` or `@predict` route (exact match; other
   kinds are F405). A hit skips the handler and the model, costs nothing and is recorded as `saved_usd` in
   `epigram costs`. Keep `per_tenant=True` (the default): `per_tenant=False` can show one tenant's answer to another
   and is F804. Answers are stored as the model gave them, so do not cache a route whose answers hold personal data.
   Background or batch work is a job, not a cached route: use the `epigram-job` skill.
9. Keep the handler thin: business logic goes in plain functions in `app/domain/`. If it needs an external system
   (payments, CRM, email), add a port with `epigram generate port <name>` and receive it in the handler by the port's
   type hint (AGENTS.md "Layering"; F511). Never a port for models, cache, jobs, secrets or storage.
10. To mask, block or validate what goes into or out of the model, use the `epigram-guard` skill. AI routes have
   default guards; do not turn them off with `unsafe_no_guard=True` to get a test to pass.
11. Keep long prompt text out of route files (F509): use `prompts/` and `prompt=` (`epigram-eval` skill).
12. Run `epigram routes` again and confirm the method, path, kind and model.

## Look up

Exact names, signatures, decorator options and config keys change between epigram versions. Look them up with
`epigram api <symbol>` and `epigram docs search "<topic>"` (or the `epigram_api` and `epigram_docs_search` MCP tools)
instead of guessing.

## Verify

- Run `epigram check` after each change. Fix every error before the next step.
- Run `epigram check --full` before you say the work is done, and report its real output.
