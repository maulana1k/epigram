---
name: epigram-review
description: Review changes to an epigram app against AGENTS.md, epigram check diagnostics and the risk ledger before they are merged or shipped. Use when the user asks for a review, after epigram-build finishes, or before epigram-ship.
---

# Review

1. Scope the change: `git diff` against the base branch (ask for the base if it is not clear).
2. Run `epigram check --full`, then `epigram check --owned` to list the risk ledger (owned customizations, `unsafe_*`
   opt-outs, disabled rules).
3. Check the diff against `AGENTS.md`:
   - routes follow file-based routing, handlers are `async def` named after the HTTP method;
   - models are called through `ctx.model` or `ctx.models[...]` with aliases from `epigram.toml`, never a provider SDK;
   - every AI route has a test that calls it through `client`;
   - no secrets or keys, no blocking calls in async handlers, no service importing a route module;
   - no user text in module variables (F512) and no tenant data in a shared cache (F517); also look in services,
     where `epigram check` does not follow it;
   - model output never runs as code, a shell command or SQL text (F518); request text stays out of system messages
     (F515); every task is kept and awaited (F514);
   - layering: `app/domain/` imports no adapter, route or I/O module (F511); ports exist only for external systems,
     each with a fake adapter and an `[adapters]` entry in `epigram.toml`;
   - no personal data in code or fixtures (F506; test data is synthetic), no provider key variable read in app code
     (F507), no request text logged with `print` or `logging`, steps timed with `ctx.trace.span` instead;
   - `log_prompts` stays `"redacted"` outside dev (F803), OTLP `include_text` stays off (F805), caches stay per
     tenant (F804);
   - guards: a changed guard has a test and an `epigram guard test` run; `unsafe_no_guard`, a weaker `[guard]` value
     (F806) or a new custom guard is a ledger entry; `pii=` on output lists the `detectors` it is meant to cover;
   - prompts: no recorded version edited in place (F211), a changed prompt has a suite (F508) and an eval result;
     no eval case, `min_score` or baseline weakened to pass;
   - every epigram name used exists (`epigram api <symbol>`);
   - every new ledger entry or disabled rule has a reason the user gave.
4. For an independent read, ask the `epigram-reviewer` subagent to review the same diff.
5. Report findings by severity with `file:line` and a concrete fix. Do not change code unless the user asks.

## Look up

Exact names, signatures, decorator options and config keys change between epigram versions. Look them up with
`epigram api <symbol>` and `epigram docs search "<topic>"` (or the `epigram_api` and `epigram_docs_search` MCP tools)
instead of guessing.

## Verify

- Run `epigram check` after each change. Fix every error before the next step.
- Run `epigram check --full` before you say the work is done, and report its real output.
