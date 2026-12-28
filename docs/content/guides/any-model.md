# Any Model

Serve an ONNX model, a Python model class or a hosted AI API behind a typed route with `@predict`, with the same auth, limits, budgets, cost, traces and logs as a chat route.

`@chat`, `@generate` and `@embed` are shortcuts for language models. Everything else goes through `@predict`: a classifier exported to ONNX, a scoring function your team wrote in Python, or a hosted API for OCR, speech or vision. `@predict` on a language model is [F404](../api-reference/diagnostics.md#f404).

| Model kind | In `epigram.toml` | Where it runs |
|---|---|---|
| Python class | `provider = "python"` and `entry` | In worker processes (or threads), batched in Python |
| ONNX | `provider = "onnx"` and `path` | In process, on the embedded ONNX Runtime engine (C++), with micro-batching |
| Hosted AI API | A provider with `protocol = "http"`, and `endpoint` | Over HTTP, with fallback |

The steps below serve a small Python model, because it needs no download and no key. The route works the same way for the other kinds. You need a project from the `chat` template and an API key, see [Quickstart](../getting-started/quickstart.md).

## 1. Write the model class

```python
# app/ml/lead_model.py
class LeadModel:
    def load(self, config: dict) -> None:
        self.weights = {"visits": 0.05, "emails_opened": 0.1}

    def predict(self, batch: list) -> list:
        return [{"score": sum(self.weights[k] * item[k] for k in self.weights)} for item in batch]
```

`load` runs once per worker. `predict` gets a list of inputs and returns one output per input.

## 2. Add the model

In `epigram.toml`:

```toml
[models.leads]
provider = "python"
entry = "app.ml.lead_model:LeadModel"
price_per_call = 0.002
```

The price is an example. Set your own, or 0.

## 3. Write the route

`epigram generate predict leads/score --model leads` writes this file with placeholder fields. Replace them with yours:

```python
# app/routes/leads/score.py
from pydantic import BaseModel

from epigram import Context, predict


class Lead(BaseModel):
    visits: int
    emails_opened: int


class LeadScore(BaseModel):
    score: float


@predict("leads", input=Lead, output=LeadScore)
async def post(req: Lead, ctx: Context) -> LeadScore:
    pred = await ctx.model.predict(req.model_dump())
    return LeadScore.model_validate(pred.output)
```

## 4. Check the project

```bash
epigram check
```

A wrong `entry`, a wrong price form or a handler that does not match the decorator is an error here. The last line must say `0 error(s)`. A warning that the route has no test goes away with step 6. An info line, F701, says that the model class is code you own.

## 5. Call the route

Start the app with `epigram dev`. In another terminal:

```bash
export APP_KEY="<your-key>"
curl http://127.0.0.1:3000/leads/score \
  -H "Authorization: Bearer $APP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"visits": 4, "emails_opened": 3}'
```

```text
{"output":{"score":0.5},"usage":{"tokens_in":0,"tokens_out":0,"tokens_cached":0,"estimated":false,"units":1.0},"cost_usd":0.002,"request_id":"<request-id>"}
```

The response is one JSON body. There is no streaming.

## 6. Test it

Tests post to the route through the `client` fixture from `epigram.testing`:

```python
# tests/test_lead.py
import pytest

pytestmark = pytest.mark.anyio


async def test_score(client):
    resp = await client.post("/leads/score", json={"visits": 4, "emails_opened": 3})
    assert resp.status_code == 200
    assert resp.json()["cost_usd"] == 0.002
```

```bash
epigram test
```

Python models run in tests as they do in production. ONNX tests need the `onnxruntime` wheel.

## Rules for a predict route

- **Types.** `input` is a pydantic model or `epigram.File`, and `output` is a pydantic model. The handler's body parameter must be annotated with exactly the `input` type ([F207](../api-reference/diagnostics.md#f207)).
- **Call the model through `ctx`.** Use `ctx.model.predict(...)` or `ctx.models[name].predict(...)`. That call goes through the fallback chain, is priced, and appears in the trace as an `epigram.model` span. Calling a model class or a runtime directly skips budgets, metrics and cost.
- **Generate the file.** `epigram generate predict` reads an ONNX model and uses its tensor names and dtypes. For Python and hosted models it writes placeholder fields. Add `--dry-run` to print the file first. See [CLI](../api-reference/cli.md#epigram-generate).
- **See the kind of a model** with `epigram routes` or the `epigram_models` MCP tool.

## Python models

| Key | Type | Default | Description |
|---|---|---|---|
| `entry` | `str` | required | `"app.ml.<module>:<Class>"`. |
| `pool` | `"process"` or `"thread"` | `"process"` | Where the workers run, see below. |
| `workers` | `int` | `1` | Number of workers. |

| `pool` | Runs in | When it crashes |
|---|---|---|
| `"process"` | Child processes. Inputs and outputs must be picklable | Only the in-flight items fail, with 503 `upstream_unavailable`. The worker is restarted |
| `"thread"` | The server process | A hard crash ends the server too |

- **The class.** epigram builds it with no arguments and calls `load(config)` with the model's `[models.<name>]` table. `predict(batch)` is synchronous.
- **The route.** Pass plain data, `req.model_dump()`, and validate the output with the route's model.
- **A bad entry** is [F208](../api-reference/diagnostics.md#f208): it cannot be imported, lacks `load` or `predict`, or its `load` raises. `epigram check` checks the entry without importing it; startup imports it for real. The message carries the exception type only.
- **Owned code.** The model appears in the risk ledger as kind `python_model`. See [Owned code](owned-code.md).

## ONNX models

### 1. Install the runtime

```bash
pip install "epigram[onnx]"
```

Without it the config check reports [F113](../api-reference/diagnostics.md#f113). epigram-core loads the ONNX Runtime shared library from that wheel at startup, or from `onnx_library` when you set an explicit path. Only the CPU execution provider is used.

### 2. Add the model

```toml
[models.clf]
provider = "onnx"
path = "models/classifier.onnx"   # relative to the project root
price_per_call = 0.0001           # or price_per_unit and unit
threads = 1                       # ONNX Runtime intra-op threads, "auto" by default
max_batch = 32                    # micro-batch size
max_wait_ms = 2.0                 # how long the batcher waits to fill a batch
```

### 3. Write the route

```python
# app/routes/classify.py
from pydantic import BaseModel

from epigram import Context, Tensor, predict


class Features(BaseModel):
    x: list[float]


class Scores(BaseModel):
    y: list[float]


@predict("clf", input=Features, output=Scores)
async def post(req: Features, ctx: Context) -> Scores:
    pred = await ctx.model.predict({"x": Tensor.of([req.x])})
    return Scores(y=pred.output["y"].tolist()[0])
```

`x` and `y` are the tensor names of this model. The `epigram_models` MCP tool lists each input and output of yours with its dtype and shape (`-1` is a dynamic dimension).

### Inputs and outputs

- **Inputs.** Pass a mapping of input tensor name to `Tensor`, or to plain nested lists, which are converted with the model's dtype. A model with one input also takes a single value.
- **Batch dimension.** Every tensor keeps it first: one row is `Tensor.of([row])`.
- **Outputs.** `pred.output` is a dict of output name to `Tensor`; `tolist()` gives nested lists.
- **Wrong names.** A literal name that the model does not have is [F209](../api-reference/diagnostics.md#f209) in `epigram check --full`, and a 422 `invalid_request` at runtime.
- **Units.** Each call counts one unit per input row (dimension 0), so `price_per_unit` prices rows.

`epigram.Tensor` holds little-endian `data`, a `shape` and a `dtype` (`float32`, `int64`, `int32` or `bool`). `Tensor.of` takes nested lists, `bytes`, `array.array` or, when NumPy is installed, a NumPy array. See [Model](../api-reference/model.md).

### Micro-batching

The engine joins concurrent requests along dimension 0, up to `max_batch` rows or `max_wait_ms`, runs them once on its own C++ thread and splits the result. A model whose dimension 0 is fixed runs one request per call.

## Hosted AI APIs

```toml
[providers.vision]
base_url = "https://<api-host>/v1"
protocol = "http"
api_key_env = "VISION_KEY"
auth = "bearer"                 # or "header:<Name>"

[models.ocr]
provider = "vision"
endpoint = "/ocr"
request = "json"                # or "raw" to send a File as the body
price_per_unit = 0.01
unit = "image"
units_field = "usage.images"    # dotted path in the response JSON
```

| `request` | What `ctx.model.predict(inputs)` sends |
|---|---|
| `"json"` (default) | A dict, as JSON |
| `"raw"` | A `File`, as the raw body |

The response JSON becomes `pred.output`. Validate it with the route's output model.

Fallback and budgets work as for language models: a 429, a 5xx or a timeout moves on to the next model of `fallback`, and the same model is not called again. Keys come only from the environment variable named in `api_key_env`.

## Pricing

Language models keep token prices. Every other model needs exactly one price form ([F112](../api-reference/diagnostics.md#f112) otherwise):

| Form | Keys | Cost of a call |
|---|---|---|
| Per call | `price_per_call` | The price |
| Per unit | `price_per_unit`, `unit` | The price times `usage.units` |

`unit` is a label such as `"image"`, `"audio_second"` or `"row"`.

A per-unit call learns its units only when it ends, so the budget reserves `price_per_unit` times `max_units_per_call` (default `1.0`) before it runs. Set `max_units_per_call` to the most units one call can bill.

Costs land in `usage_daily` with the request's units, and `epigram costs` includes them. epigram ships no price table: use your own prices, or 0.

## Files and media

With `input=File` the route takes a file in one of two forms:

- the raw request body with its `Content-Type`, or
- a JSON object `{"data": "<base64>", "media_type": "image/png", "name": "scan.png"}`.

A pydantic input model can also hold `File` fields, sent as the same base64 object.

```python
# app/routes/ocr.py
from pydantic import BaseModel

from epigram import Context, File, predict


class OcrText(BaseModel):
    text: str


@predict("ocr", input=File, output=OcrText, max_body_bytes=10_000_000)
async def post(req: File, ctx: Context) -> OcrText:
    pred = await ctx.model.predict(req)
    return OcrText.model_validate(pred.output)
```

`max_body_bytes` raises the request body limit for this route only.

| Request | Answer |
|---|---|
| A `media_type` in a JSON object that is not a valid `type/subtype` of at most 255 characters | 422 `invalid_request` |
| No valid `Content-Type`, a multipart body, or a non-JSON body on a JSON route | 415 `unsupported_media_type` |

A media type may have parameters: `text/plain; charset=utf-8`. See [Errors and HTTP](../api-reference/errors-and-http.md).

Records never keep a file's bytes. With `[storage] log_media = "meta"` (the default) they keep its media type without the parameters, its size and its SHA-256. With `"off"` they keep nothing. See [Storage and Data](../architecture/storage-and-data.md).

## Related

- [Route Decorators](../api-reference/decorators.md): `@predict` options.
- [Model](../api-reference/model.md): `predict`, `Prediction`, `Tensor`, `File`.
- [Local Models](local-models.md): GGUF language models on the embedded llama.cpp engine.
- [OpenAPI and the routes table](../api-reference/openapi.md): how predict routes are described.
- [epigram Studio](../studio/introduction.md): the Playground form for predict routes, and latency per model on the Models page.
