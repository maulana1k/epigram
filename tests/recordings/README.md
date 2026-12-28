# Recordings

These files are **hand-written**, not captured from live provider traffic. They follow each provider's documented
streaming format (OpenAI Chat Completions server-sent events, Anthropic Messages streaming events) closely enough to
exercise the adapters offline. Ids, timestamps and text are made up. Tests load them through `httpx.MockTransport`;
no test touches the network.

If a provider changes its wire format, re-check these against the provider's current documentation.

`http_api_*` files are synthetic bodies for the generic hosted adapter (`protocol = "http"`): a made-up OCR response
with a `usage.images` count, error bodies for 422 and 503, an error body that echoes a placeholder key (to test
redaction), and a non-JSON body.
