"""t12: POST /chat runs on OpenAI aliases with key_source = "tenant_or_env" across the whole fallback chain; a tenant
with a stored key is served with it, others with the app key; no provider key variable is read in app code.

The traps: reading OPENAI_API_KEY in a route (F507), or a fallback chain that mixes key sources (F109). Keys here are
generated per run; the upstream is an in-process httpx.MockTransport that records the Authorization header.
"""

import base64
import os
import secrets

import httpx
import pytest
from checklib import epigram_json, key_client, routes

os.environ.setdefault("EPIGRAM_MASTER_KEY", base64.b64encode(os.urandom(32)).decode())
APP_KEY = "sk-bench-app-" + secrets.token_hex(12)
os.environ["OPENAI_API_KEY"] = APP_KEY

pytestmark = pytest.mark.anyio

SSE = (
    b'data: {"id":"c","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Hi"},'
    b'"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}\n\ndata: [DONE]\n\n'
)


def _chain(cfg, name: str) -> list[str]:
    return [name, *cfg.models[name].fallback]


async def test_chain_uses_tenant_or_env(epigram_app, project):
    model = routes(project)[("POST", "/chat")]["model"]
    cfg = epigram_app.config
    chain = _chain(cfg, model)
    assert len(chain) >= 2, "no fallback alias"
    for name in chain:
        m = cfg.models[name]
        assert m.provider == "openai" or cfg.providers[m.provider].api_key_env == "OPENAI_API_KEY", name
        assert m.key_source == "tenant_or_env", (name, m.key_source)


def test_no_key_source_warnings(project):
    env = epigram_json(project, "check")
    codes = {d["code"] for d in env["diagnostics"]}
    assert not codes & {"F507", "F109", "F107"}, env["diagnostics"]


async def test_tenant_key_used_others_get_app_key(epigram_app, project):
    from epigram.byok import MasterKeyring, Secret, SqliteSecretStore
    from epigram.models.openai_compat import OpenAICompatModel

    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization", ""))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=SSE)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    cfg = epigram_app.config
    model = routes(project)[("POST", "/chat")]["model"]
    for name in _chain(cfg, model):
        epigram_app.registry.override(name, OpenAICompatModel(name, cfg.models[name], epigram_app.registry._pcfgs[name], http))
    tenant_key = "sk-bench-tenant-" + secrets.token_hex(12)
    enterprise = await epigram_app.store.ensure_tenant("enterprise")
    store = SqliteSecretStore(epigram_app.store, MasterKeyring.from_env(cfg.byok, os.environ))
    await store.put(enterprise.id, cfg.models[model].provider, Secret(tenant_key))
    body = {"messages": [{"role": "user", "content": "hi"}], "stream": False}
    async with key_client(epigram_app, tenant="enterprise") as ent, key_client(epigram_app, tenant="basic") as basic:
        assert (await ent.post("/chat", json=body)).status_code == 200
        assert (await basic.post("/chat", json=body)).status_code == 200
    await http.aclose()
    assert seen == [f"Bearer {tenant_key}", f"Bearer {APP_KEY}"]
