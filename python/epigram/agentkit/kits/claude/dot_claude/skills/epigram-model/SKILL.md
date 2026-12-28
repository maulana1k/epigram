---
name: epigram-model
description: Add, switch or configure an LLM in epigram.toml, such as a model alias, a provider, a fallback chain, prices, a local GGUF model or the mock model. Use when the user wants a different model or provider, fallback, cost settings or local inference.
---

# Add or switch a model

1. Models are declared only in `epigram.toml` as named aliases; routes and `ctx.models[...]` use the alias. Never
   import a provider SDK in app code (F501).
2. Look up the keys before you write them: the `epigram_config_schema` MCP tool or `epigram schema config`, then
   `epigram docs search "models fallback"` or `epigram docs search "local models"`. Unknown keys are F101.
3. Provider keys come only from environment variables named in the provider's config. Never write a key value in
   any file, never read `.env`, and never read the key variable in app code (F507). Ask the user to set the variable;
   F106 warns when it is not set.
   When tenants bring their own key, set `key_source = "tenant"` (or `"tenant_or_env"`) on the model and keep every
   model of one fallback chain on the same key source (F109). Tenant keys need `EPIGRAM_MASTER_KEY` (F108); the user
   stores keys with `epigram byok set`, which you never run on your own.
4. Never invent a model ID or a price. Write `<model-id>` and ask the user for the provider's model ID and their
   prices. Wrong prices make budgets and cost reports wrong.
5. A fallback lists other aliases in order; an unknown alias is F104. Check the chain with `epigram routes`.
6. For a local GGUF model, ask the user for the file path. Do not download models unless asked.
7. Schema output (`guard.output(schema=...)`, `epigram-guard` skill): a local model is held to the schema by a
   grammar, so keep it to objects, arrays, strings (`maxLength`), numbers without ranges, booleans, null, enums
   and `$ref`. `pattern`, `format`, free-form dicts or recursion are F407 (also when only a fallback is local).
   Set `structured_output = true` on a provider only when the user confirms the server supports it.
8. To try a new model on part of the tenants, add it as its own entry and set `canary = "<entry>"` and
   `canary_weight` on the current one (F116 when invalid); never pick a model with `random` in a handler. Compare with
   `epigram canary status`. The user decides the weight and promotes by editing `epigram.toml`.
9. Tests run on scripted models (`mock_model` from `epigram.testing`), so they need no keys. Keep it that way.
10. Run `epigram doctor` to check config, models and storage.

## Look up

Exact names, signatures, decorator options and config keys change between epigram versions. Look them up with
`epigram api <symbol>` and `epigram docs search "<topic>"` (or the `epigram_api` and `epigram_docs_search` MCP tools)
instead of guessing.

## Verify

- Run `epigram check` after each change. Fix every error before the next step.
- Run `epigram check --full` before you say the work is done, and report its real output.
