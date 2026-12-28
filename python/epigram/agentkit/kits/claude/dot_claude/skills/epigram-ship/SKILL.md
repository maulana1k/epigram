---
name: epigram-ship
description: Final checklist before releasing an epigram app, covering the full check, the risk ledger, production config and the build output. Use when the user says ship, release or deploy, or asks for a production build.
---

# Ship

1. `epigram check --full` passes with no errors. Show the user every warning and get a decision on each.
2. `epigram check --owned`: the user knows and accepts every ledger entry (owned code, `unsafe_*` opt-outs, disabled
   rules).
3. Production config: run `epigram doctor --profile prod`. Confirm with the user that production models are real
   providers (not `mock`), prices are theirs, and provider keys are set as environment variables where the app runs.
   With tenant keys, `EPIGRAM_MASTER_KEY` must be set there too, and the user must keep a copy: a lost master key makes
   every stored tenant key unrecoverable. With OTLP export, doctor checks the endpoint answers.
4. Guards: `epigram doctor` lists what each route runs on input and output. The user confirms it, and every route
   with `unsafe_no_guard`. Run `epigram guard test` with made-up text on the routes that rely on a guard.
5. Evals: each prompt that changed passes `epigram eval <suite>` against its baseline on a real or local model (a mock
   run proves nothing about quality). A paid run needs the user's yes.
6. Data: `log_prompts` is `"redacted"` or `"off"` in production, and the user has a retention plan
   (`log_retention_days`). One server per data directory: scale with more instances, not `--workers`.
7. Build: `epigram build` writes `.epigram/output/`; its manifest lists every environment variable the app needs.
   `epigram build --help` shows the image option. To deploy to the user's own server, show them
   `epigram deploy --dry-run` first (guide: `epigram docs read guides/deploy`). Never ask for or print a secret value.
8. `git status`: `.env`, `.env.*` and `epigram-data/` must not be tracked. Commit, push or deploy only when the user
   asks.
9. Report what you ran and its real output.

## Look up

Exact names, signatures, decorator options and config keys change between epigram versions. Look them up with
`epigram api <symbol>` and `epigram docs search "<topic>"` (or the `epigram_api` and `epigram_docs_search` MCP tools)
instead of guessing.

## Verify

- Run `epigram check` after each change. Fix every error before the next step.
- Run `epigram check --full` before you say the work is done, and report its real output.
