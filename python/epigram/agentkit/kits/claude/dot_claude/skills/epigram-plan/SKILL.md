---
name: epigram-plan
description: Turn a feature request or spec into a short, numbered implementation plan for an epigram app before any code is written. Use when the user asks for a new feature, a change that touches several routes, services or models, or says plan, design or spec.
---

# Plan a feature

1. Read `AGENTS.md` and the request. Ask the user about anything that changes behaviour and is not stated: which
   model, prices, auth, what data is kept. Do not invent it.
2. Survey what exists: `epigram routes`, `app/services/`, `epigram.toml`, and `epigram api` or `epigram docs search` for
   each epigram feature you plan to use.
3. Write numbered steps. Each step is one small change that ends with `epigram check` passing and names the files it
   adds or changes (route paths, services, model aliases) and the test that proves it.
4. Note the diagnostics a step could trigger (for example F503 for an AI route without a test) and how it avoids
   them.
5. Write no code in this skill. Show the plan, get the user's yes, then use `epigram-build`.

## Look up

Exact names, signatures, decorator options and config keys change between epigram versions. Look them up with
`epigram api <symbol>` and `epigram docs search "<topic>"` (or the `epigram_api` and `epigram_docs_search` MCP tools)
instead of guessing.

## Verify

- Run `epigram check` after each change. Fix every error before the next step.
- Run `epigram check --full` before you say the work is done, and report its real output.
