# Tenant Keys (BYOK)

Let each tenant bring its own provider key (BYOK), stored encrypted, and choose per model whether requests use the tenant's key or the app's key.

A tenant's key is stored in the project's database, encrypted with a master key that only you hold. Each model says which key it uses. The steps below set this up for one model and one tenant. They need a project, see [Quickstart](../getting-started/quickstart.md).

## 1. Install the extra

It adds the `cryptography` package:

```bash
pip install "epigram[byok]"
```

## 2. Create a master key

Generate one, then set it in the server's environment:

```bash
python -c "import base64, os; print(base64.b64encode(os.urandom(32)).decode())"
export EPIGRAM_MASTER_KEY="<base64 key>"
```

> **Warning:** If the master key is lost, every stored tenant key is unrecoverable. Keep it in your secret manager, and keep old master keys until `epigram byok rewrap` has run.

## 3. Choose the key source of a model

```toml
[providers.openai]
api_key_env = "OPENAI_API_KEY"

[models.fast]
provider = "openai"
name = "<model-id>"
price_in_per_mtok = 0    # your provider's prices
price_out_per_mtok = 0
key_source = "tenant"
```

With `"tenant"`, only tenants with a stored key can use the model. The other values are in [Key sources](#key-sources).

## 4. Create the tenant

A tenant exists once it has an API key:

```bash
epigram keys create --tenant acme
```

## 5. Store the tenant's provider key

Run this where the master key is set, with the tenant's key in the variable `ACME_OPENAI_KEY`:

```bash
printf '%s' "$ACME_OPENAI_KEY" | epigram byok set --tenant acme --provider openai
```

```text
Stored the openai key for tenant "acme" (sha256:<8 hex>, master key mk-<12 hex>)
```

On a terminal, leave out the pipe and paste the key at a hidden prompt. The command never takes the key as an argument, so the key does not land in shell history. `--provider` is the provider name used in `[models.*] provider`.

## 6. Check what is stored

```bash
epigram byok list
```

```text
TENANT  PROVIDER  FINGERPRINT      MASTER KEY       CREATED                    ROTATED
------  --------  ---------------  ---------------  -------------------------  -------------------------
acme    openai    sha256:<8 hex>   mk-<12 hex>      <ISO 8601>                 <ISO 8601>
```

The list shows a fingerprint and the id of the master key that encrypted the key, never the key itself.

## 7. Send a request as the tenant

Start the app and call a route of the model with the API key from step 4. The request now uses the tenant's provider key. A tenant without a stored key gets 403:

```text
{"error":{"code":"provider_key_missing","message":"no openai key is stored for this tenant (key_source = \"tenant\")","request_id":"<request-id>"}}
```

> **Note:** A running server remembers for `[byok] cache_ttl_s` seconds (60 by default) which key a tenant has, or that it has none. A key that you store, replace or delete from the command line can take that long to count.

To remove a key, run `epigram byok delete --tenant acme --provider openai`. See [CLI](../api-reference/cli.md#epigram-byok).

## Key sources

| `key_source` | Tenant has a stored key | Tenant has none |
|---|---|---|
| `"env"` (default) | The app key | The app key |
| `"tenant"` | The tenant's key | `provider_key_missing` (403) before any model is called. Never the app key |
| `"tenant_or_env"` | The tenant's key | The app key |

The app key is the one in `providers.<name>.api_key_env`. When a `"tenant_or_env"` model has neither key, the request also fails with `provider_key_missing`.

Rate limits and budgets apply to tenant-key traffic too, which protects the tenant's own provider account.

A configuration that cannot work is reported:

| Code | Problem |
|---|---|
| [F108](../api-reference/diagnostics.md#f108) | A model uses tenant keys and the master key is missing |
| [F113](../api-reference/diagnostics.md#f113) | The `byok` extra is not installed |
| [F109](../api-reference/diagnostics.md#f109) | A fallback chain mixes key sources, so cost moves between the tenant and the app when a fallback happens |

## How keys are encrypted

- Each key is encrypted with AES-256-GCM and stored in the metadata database (table `tenant_secrets`). Each encryption uses a fresh random 96-bit nonce.
- The encryption is bound to the tenant id and the provider name, so a stored value copied to another tenant or provider does not decrypt.
- The master key is never stored by epigram. It comes from an environment variable, `EPIGRAM_MASTER_KEY` by default.

## Rotate the master key

1. Generate a new master key.
2. Set it as `EPIGRAM_MASTER_KEY` and put the old one in `EPIGRAM_MASTER_KEY_PREVIOUS` (comma-separated for several). Old keys only decrypt.
3. Run `epigram byok rewrap`. It re-encrypts every stored key under the new master key, in one transaction, and prints `Re-encrypted <n> stored key(s) under master key mk-<12 hex>`.
4. Run `epigram byok list` and check that every row shows the new master key id.
5. Remove the old key from `EPIGRAM_MASTER_KEY_PREVIOUS`.

If a stored key cannot be decrypted with any key you gave, step 3 reports [F902](../api-reference/diagnostics.md#f902) and changes nothing.

The variable names and `cache_ttl_s` are set in [`[byok]`](../api-reference/configuration.md#byok).

## Costs by key source

Usage rows record whether a request used the app key (`env`) or a tenant key (`tenant`):

```bash
epigram costs --by key_source --since 30d
```

## Testing

The server refuses to start without the master key when a model uses tenant keys, and the test fixtures start the app, so tests need one too. Generate a throwaway key in `tests/conftest.py`, never a real one:

```python
import base64
import os

os.environ.setdefault("EPIGRAM_MASTER_KEY", base64.b64encode(os.urandom(32)).decode())

pytest_plugins = ["epigram.testing"]
```

A model replaced with `mock_model` from `epigram.testing` takes no provider key, so tests need no tenant key and no app key. `epigram doctor` checks that the master key loads; Studio lists stored keys by fingerprint on the Tenant provider keys tab of its Keys page.

## What epigram never does with a key

- It never logs or prints a tenant key or the master key, and never puts one in the event log, a usage row, a trace, an error message or `--json` output. An upstream error body that echoes the tenant key is masked as `****`.
- In Python, `epigram.byok.Secret` hides its value: `repr` and `str` give `Secret('****')`, and pickling is refused. Call `reveal()` only where the key is sent.

### Limits of this protection

Python strings cannot be reliably wiped from memory. epigram overwrites the master key buffers it owns when it is done with them, and keeps decrypted keys only in a short-lived cache. Copies made by the interpreter, `cryptography`, OpenSSL and the HTTP client are outside its control.

A platform that needs more can implement the `SecretStore` protocol on a KMS (key management service).

## Related

- [Security](security.md)
- [Models and Fallback](models-and-fallback.md)
- [epigram.toml](../api-reference/configuration.md)
- [Diagnostics](../api-reference/diagnostics.md)
