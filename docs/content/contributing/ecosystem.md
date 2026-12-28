# Portability and Seams

How epigram apps stay portable: one build output and a set of seams that keep storage, state, config and model weights replaceable.

epigram is an open-source framework. Services around it may be considered later; nothing is planned or committed (decision ADR-011).

## What epigram includes

- **Framework:** the Python API and the C++ core.
- **CLI and templates:** `epigram new`, `epigram dev`, `epigram build`, `epigram deploy` (to a server you own), templates `chat`, `minimal` and `local`.

The framework serves any AI model, not only LLMs: classic ML, deep learning and calls to any AI provider API (decision ADR-014, milestone M8). The seams below apply to every model type. The licence is Apache-2.0 (ADR-103), see [Decision Records](decisions.md).

## Build output (C1)

`epigram build` writes `.epigram/output/`:

- `manifest.json`: epigram version, routes (kinds and methods), models (provider and resource needs such as RAM and GPU), required environment variables, health endpoints and the profile.
- A `Dockerfile`, and a `Dockerfile.dockerignore` that keeps data, secrets and model files out of the build.

`epigram build --image <tag>` also builds an OCI container image. It needs Docker.

Any container host can deploy from this output. The manifest is how a host knows what an app needs before it runs it.

## Seams

| # | Seam | In v0.1.0 | Could be replaced by |
|---|---|---|---|
| C2 | Storage behind interfaces | SQLite and evlog files | Postgres, object storage, a log pipeline |
| C3 | Shared state behind interfaces | Rate limits and budgets in process | A shared store so limits hold across instances |
| C4 | Config and secrets from environment only | Already true | Any secrets manager that sets environment variables |
| C5 | Health, readiness, graceful drain | `/healthz`, `/readyz`, `drain_seconds` | Any orchestrator that uses these endpoints |
| C6 | No telemetry by default | Already true; trace export over OTLP is opt-in (see [Observability](../guides/observability.md)) | Not applicable |
| C7 | Model weights outside the image | Mounted `models/` path | A shared model cache |

Without the seams, storage, shared state and weights would be tied to the local machine, and moving an app to another host would need app changes. With them, a host replaces the implementation behind each interface. See [Decision Records](decisions.md).

## Where epigram sits next to model hosts

| | What it does |
|---|---|
| Hosted inference service (for example Replicate, Modal or Hugging Face endpoints) | Runs models on GPUs behind an API |
| epigram | The layer above: your app's routes, keys, tenants, limits, budgets, PII handling, traces and agent tooling |

An epigram app calls such a service as one more provider, through the generic `protocol = "http"` adapter or a provider adapter, and can fall back between them. epigram does not try to be a GPU cloud.

## Related

- [Roadmap](roadmap.md)
- [Storage and Data](../architecture/storage-and-data.md)
- [CLI](../api-reference/cli.md)
