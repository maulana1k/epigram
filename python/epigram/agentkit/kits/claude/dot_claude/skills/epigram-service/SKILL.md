---
name: epigram-service
description: Add or change a shared service class in app/services/ that epigram injects into handlers by type hint, with singleton or request scope and optional startup and shutdown. Use when logic is shared by several routes, holds a connection or cache, or keeps per-request state.
---

# Add a service

1. Preview with `epigram generate service <ClassName> --dry-run` or the `epigram_generate` MCP tool, then write it.
2. A service is a class decorated with `@service` in `app/services/`. epigram finds it at startup; do not register it.
   Use it by adding a parameter with the class as its type hint to a handler or to another service's constructor.
3. Scope: singleton (the default) for connections and caches; request scope for state that belongs to one request.
   Check the exact decorator form with `epigram api service` and the lifecycle with `epigram docs search "services"`.
4. Injection errors are caught before the app starts: F301 unresolvable parameter, F302 service cycle, F303
   singleton depending on a request-scoped service.
5. Services never import route modules (F505). Move shared code into the service instead.
6. Read settings through the injected config and secrets from environment variables, never literals (F502).
7. Test the behaviour through the routes that use the service, with the `client` fixture from `epigram.testing`.

## Look up

Exact names, signatures, decorator options and config keys change between epigram versions. Look them up with
`epigram api <symbol>` and `epigram docs search "<topic>"` (or the `epigram_api` and `epigram_docs_search` MCP tools)
instead of guessing.

## Verify

- Run `epigram check` after each change. Fix every error before the next step.
- Run `epigram check --full` before you say the work is done, and report its real output.
