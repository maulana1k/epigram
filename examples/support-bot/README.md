# support-bot

A small epigram app: a support chat route that looks up FAQ entries in a `KnowledgeBase` service and hands them to the
model as context. It runs on a mock model by default (no keys, no model file) and on a local GGUF model with the
`local` profile.

```text
epigram.toml                        settings, mock model "fast", [profile.local] with a local model
app/routes/chat.py                  POST /chat, uses the KnowledgeBase service
app/services/knowledge_base.py      in-memory FAQ list with naive keyword search
tests/test_support_bot.py           tests using epigram.testing
```

## Run it

From the repository root, after `make venv`:

```bash
cd examples/support-bot
../../.venv/bin/epigram dev          # http://127.0.0.1:3000, prints the dev admin key at first start
```

In another terminal (use the key `epigram dev` printed):

```bash
curl -N http://127.0.0.1:3000/chat \
  -H "Authorization: Bearer <your-key>" -H "Content-Type: application/json" \
  -d '{"messages": [{"role": "user", "content": "How do I get a refund?"}]}'
```

The mock model answers with a fixed reply; the point of the mock is to show the route, the service and the pipeline
(auth, limits, logging, costs) working without a model. Check what happened with `epigram logs tail` and `epigram costs`.

## Use a local model

```bash
mkdir -p models
ln -s /path/to/your-model.gguf models/model.gguf     # any chat GGUF file
../../.venv/bin/epigram dev --profile local
```

The same curl command now streams a real answer, using the FAQ entries as context.

## Test it

```bash
../../.venv/bin/epigram test
```

The tests use `epigram.testing` (`client`, `mock_model`) and run on the mock model. One test runs the `local` profile
against a real model: it is skipped unless `EPIGRAM_TEST_MODEL` points to a GGUF file.

```bash
EPIGRAM_TEST_MODEL=/path/to/your-model.gguf ../../.venv/bin/epigram test
```
