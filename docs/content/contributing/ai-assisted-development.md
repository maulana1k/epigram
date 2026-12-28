# AI-Assisted Development

How the team builds epigram with AI coding agents, so that agent output stays correct, reviewable and consistent with the design.

## Why a process

AI agents write code fast, but they also fill gaps with guesses. In epigram a wrong guess can leak PII, overspend a budget or crash the server from native code. The process below keeps humans in charge of decisions and lets agents do the volume work.

The rule of thumb: **agents implement decisions; they do not make them.** Any decision belongs in the architecture docs, a plan or a [Decision Record](decisions.md) before code is written.

## The three phases

| Phase | Who | Input | Output |
|---|---|---|---|
| 1. Plan | Strongest model, high effort, plus a human | Architecture docs, decision records, current code | A written plan, linked from the issue or pull request |
| 2. Implement and test | Fresh session, mid-tier model, medium effort | The plan and the docs it names | Code, tests, docs updates, real test output |
| 3. Review | Fresh session, strongest model | The diff and the plan (not the implementer's summary) | Findings, then fixes |

Use a **fresh session** for phases 2 and 3. An implementer that also reviews its own work tends to confirm its own assumptions.

### Phase 1: plan

The implementer must need to make **no design decisions**. The plan fixes:

- exact file paths to create or change
- function and class signatures (Python and C++), error codes and return types
- test names and what each test proves
- data sources for tests (fixtures, corpora, recorded provider streams)
- the order of tasks and which tasks can run in parallel
- how each exit criterion from the [Roadmap](roadmap.md) will be measured

If the plan is vague, stop and fix the plan. Savings from cheaper implementation models disappear when the plan leaves gaps.

### Phase 2: implement and test

Instructions for the implementing agent:

- Read `AGENTS.md`, the plan and the docs pages it names. Nothing else is required.
- Work task by task in plan order. One commit per task.
- Write the test first when the plan names one.
- Run the real tests: integration tests use real SQLite files and real evlog segments, not mocks. Mocks alone are not proof.
- C++ code runs under the sanitizer build before it is considered done.
- If the plan is wrong or silent on something, stop and report it. Do not invent an API.
- Paste actual test output in the pull request.

### Phase 3: review

The reviewer gets the diff and the plan. It checks:

- Does the code match the plan and the architecture docs (names, signatures, errors, behaviour)?
- Security: auth, tenant isolation, secrets in logs, PII in logs, input size limits.
- C++ safety: explicit lengths, `Result` error handling, no global state, no calls into Python from C++ threads, sanitizer and fuzz coverage.
- Tests: do they prove the behaviour, or only that the code runs?
- Docs: were the matching pages updated and `make docs-check` run?

Findings go to the implementer as a list. The implementer fixes them and runs the tests again.

## Prompt templates

Plan:

```text
Read AGENTS.md, docs/content/architecture/ and docs/content/contributing/decisions.md.
Write an implementation plan for milestone <M>, topic <topic>, as <plan>.md.
Fix every file path, signature, error code,
test name and test data source. List open questions separately instead of deciding them.
```

Implement:

```text
Read AGENTS.md and <plan>.md. Implement tasks <n> to <m> in order,
one commit per task, tests first where named. Run the real test suite and paste its output.
If the plan is unclear or wrong, stop and report; do not invent APIs.
```

Review:

```text
Review this diff against <plan>.md and the architecture docs. Do not trust the
implementer's summary. Report correctness, security, C++ memory safety, test quality and
docs drift, most severe first, each with file:line and a concrete failure scenario.
```

## What to keep human

- Decision records (accepting or rejecting a design choice)
- Security-sensitive defaults (logging, retention, auth)
- Public API names and breaking changes
- Merging to the main branch

## Keeping docs in sync

Docs are part of the change. When behaviour changes:

1. Record a changed design decision in [Decision Records](decisions.md).
2. Update the affected pages in `docs/content/`.
3. Run `make docs-check`.

Agents should search `docs/content/` for the API names they touched and update every page that mentions them.

## The docs bundle

The docs ship inside the wheel, so an agent reads the pages of the epigram version it runs. `scripts/build_llms.py` builds two files from `docs/content`:

| File in `python/epigram/_docs/` | Holds |
|---|---|
| `llms.txt` | One line per page, in `nav.json` order |
| `llms-full.txt` | Every page |

After you change a page:

1. Run `python3 scripts/build_llms.py`.
2. Commit the two files. `make docs-check` fails while they are stale.

Projects read the bundle with `epigram docs search <query>` and `epigram docs read <path>`. Every project template also has an `AGENTS.md` whose managed blocks point agents to these commands.

## Related

- [Roadmap](roadmap.md)
- [Decision Records](decisions.md)
- [Coding Standards](coding-standards.md)
- [Testing](testing.md)
