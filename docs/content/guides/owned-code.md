# Owned code

Owned code is anything in your project that skips something Epigram manages for you. Epigram does not forbid it. It records it, so a reviewer can see in one place what your team took over.

## An example

This route turns off the budget check:

```python
# app/routes/internal.py
from epigram import Chat, Context, chat, stream


@chat(model="fast", unsafe_no_budget=True)
async def post(req: Chat, ctx: Context) -> stream[str]:
    return ctx.model.stream(req.messages)
```

Print the list, called the ledger:

```bash
epigram check --owned
```

```text
KIND           WHERE                     SINCE  BYPASSES
-------------  ------------------------  -----  --------
unsafe_option  app/routes/internal.py:4  0.1.0  budget

1 owned customization(s); also in .epigram/ledger.json
```

`SINCE` is the Epigram version that first saw the entry. To remove an entry, remove the customization.

## Review it

1. Commit `.epigram/ledger.json`. Every `epigram check` writes it, and keeps `since` from the file that is there.
2. In a pull request, read a change to it like a change to a lock file. Each new line is a decision that someone should approve.

```json
{"kind": "unsafe_option", "where": "app/routes/internal.py:4", "bypasses": ["budget"], "since": "0.1.0"}
```

You also see the entries as info [F701](../api-reference/diagnostics.md#f701) in every `epigram check`. `epigram check --owned --json` prints them for scripts.

## What counts

| Kind | What you did | What you took over |
|---|---|---|
| `add_route` | Called `.add_route(...)` under `app/` | File-based routing |
| `unsafe_option` | Set an `unsafe_*` option on a route | That policy, such as auth or limits |
| `disabled_rule` | Turned off or softened a rule in `[check]` | The report of that rule |
| `ejected_file` | Edited a managed file of the [agent kit](agent-kit.md#managed-and-owned) | Its updates |
| `custom_provider` | Added a `[providers.<name>]` with a name of your own | The built-in provider clients |
| `python_model` | Used `provider = "python"` | What the model computes, and how fast |
| `custom_guard` | Used `@guard.custom(fn)` | That check |
| `shared_cache` | Used `@cache(..., per_tenant=False)` | Keeping tenants apart in the cache |
| `text_export` | Let prompt or output text leave the process | Where that text goes |
| `guard_weakened` | Made a guard weaker than its default | See [Weakened guards](#weakened-guards) |

More about some of them:

- **`add_route`** also notes when the handler has parameters or a return value without types, because the OpenAPI document then cannot describe them.
- **`unsafe_option`**: [Policy opt-outs](../api-reference/decorators.md#policy-opt-outs) lists the options.
- **`custom_provider`** means any name except `openai`, `anthropic`, `local`, `mock`, `onnx` and `python`. Epigram serves it with a generic client. Provider classes written in `app/` are not supported, so they are not a kind.
- **`python_model`**: Epigram runs your class in a worker. See [Any Model](any-model.md).
- **`shared_cache`**: one tenant's cached answer can go to another ([F804](../api-reference/diagnostics.md#f804)).
- **`text_export`** has two causes ([F805](../api-reference/diagnostics.md#f805)). `[observe.otlp] include_text = true` sends text to the OTLP endpoint. A hosted model for `[guard.classifier]`, its fallbacks and canary included, sends the text it checks to that provider.
- **`ejected_file`** also covers a file that has a `.epigram-new` file next to it.

### Weakened guards

Each of these gives one `guard_weakened` entry. Those with a code are also a warning in `epigram check`.

| Setting in `epigram.toml` | Code |
|---|---|
| `[guard] output_pii = "allow"` | [F806](../api-reference/diagnostics.md#f806) |
| `[guard] output_detectors` without `"secret"` | [F806](../api-reference/diagnostics.md#f806) |
| `[guard] images = "allow"` or `hidden_text = "allow"` | [F806](../api-reference/diagnostics.md#f806) |
| `[guard.classifier] on_error = "allow"` | [F807](../api-reference/diagnostics.md#f807) |
| `[guard] mode = "observe"` outside `dev` | [F808](../api-reference/diagnostics.md#f808) |
| `[guard] links = "allow"`, `injection = "off"` or `untrusted = "off"` | None |

| Option on a route | Code |
|---|---|
| `mode="observe"` on a guard decorator, outside `dev` | [F808](../api-reference/diagnostics.md#f808) |
| `injection="off"` in `@guard.input` | None |
| `pii="allow"`, `images="allow"` or `links="allow"` in `@guard.output` | None |

## Related

- [epigram check](epigram-check.md)
- [Security](security.md)
- [Guardrails](guardrails.md)
