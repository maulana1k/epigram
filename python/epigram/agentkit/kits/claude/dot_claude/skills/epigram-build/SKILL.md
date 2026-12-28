---
name: epigram-build
description: Implement an approved plan for an epigram app one small step at a time, with epigram check after every step. Use after the user approves a plan, or when they say build, implement or carry out the plan.
---

# Build from a plan

1. Take the steps in order, one at a time. For each step use the matching skill (`epigram-route`, `epigram-model`,
   `epigram-service`), write the test together with the code, run `epigram check`, then `epigram test` for the tests the
   step touches. Start the next step only when both pass.
2. To hand off a step, give the `epigram-implementer` subagent the step text and the files it touches. Rerun
   `epigram check` yourself when it returns; do not trust a summary.
3. If a step shows the plan is wrong, stop and agree the change with the user. No silent scope changes.
4. Never move on with a failing check, and never weaken a test to make it pass.
5. When all steps are done, use `epigram-review`.

## Look up

Exact names, signatures, decorator options and config keys change between epigram versions. Look them up with
`epigram api <symbol>` and `epigram docs search "<topic>"` (or the `epigram_api` and `epigram_docs_search` MCP tools)
instead of guessing.

## Verify

- Run `epigram check` after each change. Fix every error before the next step.
- Run `epigram check --full` before you say the work is done, and report its real output.
