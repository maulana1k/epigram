---
name: epigram-predict
description: Serve a non-LLM model behind a typed route with @predict, such as an ONNX classifier, a Python scoring class in app/ml/ or a hosted AI API (OCR, speech, vision), with per-call or per-unit prices and file uploads. Use when the user wants to expose a trained model, a scoring function or a non-chat AI API as an endpoint.
---

# Serve a model with @predict

1. See the models first: the `epigram_models` MCP tool lists each model's kind (`llm`, `onnx`, `python`, `http`),
   pricing and routes, and for ONNX models the input and output tensors (name, dtype, shape; -1 is dynamic).
   `@predict` needs an onnx, python or `protocol = "http"` model; on a language model it is F404.
2. Declare the model in `epigram.toml` (look up the keys with `epigram_config_schema` or
   `epigram docs read guides/any-model`):
   - ONNX: `provider = "onnx"`, `path = "models/<file>.onnx"`. Needs `pip install epigram[onnx]` (F113 otherwise).
   - Python class: put it in `app/ml/<module>.py` with `load(self, config: dict) -> None` and
     `predict(self, batch: list) -> list` (one output per input), then `provider = "python"` and
     `entry = "app.ml.<module>:<Class>"` (F208 when the entry is wrong).
   - Hosted API: a provider with `protocol = "http"` and the model's `endpoint`.
   Every non-LLM model needs exactly one price form: `price_per_call`, or `price_per_unit` with `unit` (F112).
   Never invent a price: ask the user, or write 0 and say so.
3. Generate the route: `epigram generate predict <path> --model <name> --dry-run` (or `epigram_generate` with
   `kind = "predict"`). For ONNX models the fields and tensor names come from the model itself.
4. The handler is `async def post(req: In, ctx: Context) -> Out` with `@predict("<model>", input=In, output=Out)`.
   `In` and `Out` are pydantic models, and the body annotation must be exactly `input` (F207). Upload bodies use
   `input=File` (raw body or base64 JSON); raise the limit with `max_body_bytes`.
5. Always call the model through `ctx.model.predict(...)`. Never import and call a model class or runtime directly
   in a route: that skips budgets, limits, metrics, cost and the trace.
6. ONNX inputs are a mapping of input tensor name to `Tensor.of([...], dtype=...)` with the batch dimension first;
   read outputs with `pred.output["<output name>"].tolist()`. Wrong names are F209 (`epigram check --full`).
7. Add a test that posts to the route through the `client` fixture and checks `output` and `cost_usd`.

Background: `epigram docs read guides/any-model`.

## Look up

Exact names, signatures, decorator options and config keys change between epigram versions. Look them up with
`epigram api <symbol>` and `epigram docs search "<topic>"` (or the `epigram_api` and `epigram_docs_search` MCP tools)
instead of guessing.

## Verify

- Run `epigram check` after each change. Fix every error before the next step.
- Run `epigram check --full` before you say the work is done, and report its real output.
