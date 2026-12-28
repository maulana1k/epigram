# API Manifest

`epigram api` prints the public epigram API as data, so people and coding agents can look a name up instead of guessing it.

## epigram api

Lists every public name, or shows one entry.

```bash
epigram api                      # every public name: kind, stability, one-line summary
epigram api chat                 # one entry: signature, docs page, options
epigram api Epigram.add_route    # a method or property of a class
epigram api pii.scan             # a name from a public submodule (epigram.pii)
epigram api --json chat          # the same entry in the JSON envelope
```

```text
cache(*, exact: bool = True, ttl: str | None = None, per_tenant: bool = True) -> Callable[[F], F]
  kind:      decorator
  stability: stable
  docs:      api-reference/guard-and-cache.md
  Exact response cache on a `@chat`, `@generate` or `@predict` route; stacks with the
  options:
    exact: bool (default True)
    ttl: str | None (default None)
    per_tenant: bool (default True)
```

The text above is the output of `epigram api cache`.

**Errors.** An unknown name is [F401](diagnostics.md#f401) with a "did you mean" hint, and exit code 1:

```text
$ epigram api chta
error F401: epigram has no public name 'chta'
  hint: did you mean 'chat'?
```

## What an entry holds

| Field | Type | Description |
|---|---|---|
| `name` | `str` | The name as you import it from `epigram`, or `<module>.<name>` for a [public submodule](#public-submodules). |
| `kind` | `str` | `class`, `function` or `decorator`. For a member of a class, `method` or `property`. |
| `signature` | `str` or `null` | From `inspect.signature`, with annotations as in the source. `null` when there is none, for example for `guard`. |
| `doc` | `str` | First line of the docstring. Can be empty. |
| `stability` | `str` | `stable` for every current name. |
| `docs` | `str` | The documentation page. |
| `options` | list | Decorators only: each option with its type, default and whether it is required. |
| `members` | list | Classes only: public methods and properties. |

The decorators are `cache`, `chat`, `embed`, `generate`, `policy`, `predict` and `service`. `guard` is a class, and `guard.input`, `guard.output` and `guard.custom` are its members.

## Public submodules

| Module | Names |
|---|---|
| `epigram.pii` | `pii.scan`, `pii.redact`, `pii.PiiSpan`, `pii.PiiKind` |
| `epigram.observe` | `observe.Trace`, `observe.SpanHandle`. A handler reaches the trace as [`ctx.trace`](context.md#ctxtrace) |
| `epigram.byok` | `byok.KeySource`, `byok.Secret`, `byok.SecretMeta`, `byok.SecretStore` |

## The committed manifest

`epigram api` reads the manifest from `python/epigram/api_manifest.json`, which is committed. The unit test `test_manifest_current` fails when the public API changes and the file does not, so every change of the public API shows up in review.

Write the file again after a change:

```bash
python -m epigram.api_manifest --write
```
