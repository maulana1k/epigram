# Configuration and Profiles

`epigram.toml` holds your settings, a profile changes some of them per environment, and an environment variable can override any of them.

This page explains how the pieces combine. [epigram.toml](../api-reference/configuration.md) lists every key.

## One file, two environments

```toml
[server]
host = "127.0.0.1"
port = 8000

[profile.dev.server]
port = 3000
```

`[server]` is the base. `[profile.dev.server]` changes only what it names, and only when the `dev` profile is active. So `epigram dev` listens on port 3000 and `epigram run` on port 8000.

See what a profile gives you, without starting a server. The report starts with the settings that apply:

```bash
epigram doctor --profile prod
```

```text
Configuration (profile prod)
  server   127.0.0.1:8000  drain 30s
  storage  <project>/epigram-data  retention 30d  log_prompts redacted
  model    fast  provider mock
```

> **Note:** `epigram dev` reloads when you save `epigram.toml`. Restart it after you change `[server]` settings or environment variables.

## Which value wins

From weakest to strongest:

1. The default of the key
2. The base table in `epigram.toml`
3. The table of the active profile
4. An environment variable

## Choose a profile

| Command | Profile without a choice |
|---|---|
| `epigram run`, `epigram build`, `epigram deploy` | `prod` |
| `epigram test` | `test` |
| `epigram dev` and the other commands | `dev` |

Choose another one with a flag or an environment variable. The flag wins:

```bash
epigram run --profile staging
EPIGRAM_PROFILE=staging epigram run
```

A profile needs no table. Without `[profile.staging]` tables, `staging` uses the base values.

## Environment overrides

Name the variable `EPIGRAM__<SECTION>__<KEY>`, with two underscores between the parts:

```bash
EPIGRAM__SERVER__PORT=9000 epigram run
EPIGRAM__LIMITS__DEFAULT__REQUESTS_PER_MIN=120 epigram run
```

| Setting | How the value is read |
|---|---|
| Text, such as `host`, `name` or `path` | As written: `123` stays the text `"123"` |
| Any other key | As TOML: numbers, `true`, `false`, `["a", "b"]` |
| A key of yours under `[app]` | A number or boolean if it is one, else text |

Upper and lower case do not matter for a name that exists: `EPIGRAM__MODELS__FAST__NAME` changes `[models.Fast]` too. A new name is made lowercase.

A key that does not exist is an error, in the file and in the environment:

```text
error: invalid configuration:
  - server.prot: Extra inputs are not permitted
```

## Keep secrets out of the file

`epigram.toml` holds the name of the variable, and the environment holds the secret:

```toml
[providers.openai]
api_key_env = "OPENAI_API_KEY"
```

Epigram never logs a provider key and removes it from errors. The same app runs on any host, because the host supplies the environment (decision C4).

> **Warning:** Never put a key in `epigram.toml` or in a profile table. Commit `epigram.toml`, and keep secrets in the environment.

## Read configuration in code

Put your own values in the `[app]` table:

```toml
[app]
max_results = 2
```

A handler or a service with a `Config` parameter receives the configuration and reads `config.app["max_results"]`. [Services](services.md#read-settings-and-open-connections) has a full example.

## What the dev profile adds

- [epigram Studio](../studio/introduction.md) at `/_epigram`, for this machine only. No other profile serves it.
- An admin key on the first start, saved in `epigram-data/dev-key.txt`. No other profile creates one.

> **Note:** Only the `dev` profile accepts this key. Any other profile answers 401 and logs a warning at startup. Keys you create with `epigram keys create` work under every profile, so do not copy your development `epigram-data/` to production.

See [Security](security.md#dev-only-surfaces).

## Related

- [epigram.toml](../api-reference/configuration.md)
- [CLI](../api-reference/cli.md)
- [Security](security.md)
