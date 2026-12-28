@AGENTS.md

<!-- epigram:managed:start id=claude v={{epigram_version}} -->
## Claude Code

`AGENTS.md` (imported above) holds the project rules. This block adds what is specific to Claude Code.

### Look things up, do not guess

- Exact names, signatures and decorator options: `epigram api <symbol>` or the `epigram_api` MCP tool.
- How a feature works: `epigram docs search "<topic>"`, then `epigram docs read <path>` (or `epigram_docs_search`,
  `epigram_docs_read`). These serve the docs of the installed epigram version.
- What routes exist: `epigram routes` or `epigram_routes`. Valid `epigram.toml` keys: `epigram_config_schema`.
- What models exist, their kinds and prices, and an ONNX model's tensor names: `epigram_models`.
- What background jobs ran, and how far they got: `epigram_jobs` (never shows the payload).

### Hooks work for you

- When a session starts, a hook adds the project state: check errors, models, jobs and routes. `epigram agent brief`
  prints it again.
- After every Edit or Write, a hook runs `epigram check --hook post` on the edited file. When it reports errors, fix
  them before anything else.
- When you try to stop, a hook runs `epigram check --hook stop` (the full check, tests included). If it fails, keep
  working until it passes. Do not try to get around a hook.

### Skills and subagents

- Skills in `.claude/skills/`: `epigram-route`, `epigram-model`, `epigram-service`, `epigram-debug`, `epigram-observe`,
  `epigram-predict`, `epigram-job`, `epigram-guard`, `epigram-eval` for single changes;
  `epigram-plan`, `epigram-build`, `epigram-review`, `epigram-ship` for a feature from spec to release.
- Subagents in `.claude/agents/`: `epigram-implementer` does one plan step; `epigram-reviewer` reviews read-only.

### Never

- Read `.env`, `.env.*` or anything under `epigram-data/`, or pass them to `epigram guard test`. Settings deny it.
- Put a provider key or other secret in code, tests or `epigram.toml`. Keys come only from environment variables.
- Put real personal data in code, tests or fixtures (F506), or log request text yourself. Use synthetic values.
- Run `epigram purge`, `epigram jobs cancel` or `epigram byok set|delete|rewrap` unless the user asked for it. Settings make them ask.
- Run `epigram eval` on a paid model, or `epigram export feedback`, unless the user asked for it.
- Edit files that epigram manages (`.claude/settings.json`, `.mcp.json`, the epigram skills and agents, the managed
  blocks here and in `AGENTS.md`). Team rules go outside the blocks; `epigram agent update` refreshes the rest.
<!-- epigram:managed:end id=claude -->
