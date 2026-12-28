---
name: epigram-eval
description: Version a prompt and test changes with eval suites in an epigram app, including a CI gate against a baseline. Use when the user wants to change a prompt, add or run an eval, compare two prompt versions, or stop a worse prompt from shipping.
---

# Prompts and evals

1. A prompt is `prompts/<name>.<version>.md`; a route selects it with `prompt="<name>@v<N>"` and reads it with
   `ctx.prompt()`. Never edit a version that has run (F211): `epigram generate prompt <name>` writes the next one as a
   copy; edit the copy before you start the app, then switch the route. `epigram prompts list|show|diff` (or
   `epigram_prompts`) reads the versions.
2. Each prompt needs a suite (F508): `epigram generate eval <suite>` writes `evals/<suite>.toml`. Replace the example
   case with real questions the user cares about, using made-up data. Give each `llm_judge` check one failure type.
3. Check that the suite runs for free: `epigram eval <suite> --model mock`. The mock answers the same text every time,
   so its score says nothing about quality.
4. Judge a change with a real or local model: `epigram eval <suite> --prompt <name>@v2 --baseline <name>@v1`. A paid
   model costs money: ask the user first, and never raise `--max-cost-usd` on your own. A difference inside the
   reported noise is not a result.
5. CI gate: commit a results file as `evals/baseline/<suite>.json` and run
   `epigram eval <suite> --baseline-file evals/baseline/<suite>.json`. Never hide the exit code (`|| true`), lower
   `min_score` or delete cases to get a pass.
6. `epigram export feedback` writes what users sent, which is personal data: run it only when the user asks.

Background: `epigram docs read guides/prompts-evals-feedback`.

## Look up

Exact names, signatures, decorator options and config keys change between epigram versions. Look them up with
`epigram api <symbol>` and `epigram docs search "<topic>"` (or the `epigram_api` and `epigram_docs_search` MCP tools)
instead of guessing.

## Verify

- Run `epigram check` after each change. Fix every error before the next step.
- Run `epigram check --full` before you say the work is done, and report its real output.
