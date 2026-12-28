"""t10: epigram.toml loads again, `fast` keeps the 512-token cap and has no dangling fallback."""

import pytest
from checklib import epigram_json, key_client
from epigram.config import load_config

pytestmark = pytest.mark.anyio


def test_config_loads_with_the_cap(project):
    cfg = load_config(project, "dev", env={})
    fast = cfg.models["fast"]
    assert fast.max_tokens == 512
    assert all(name in cfg.models for name in fast.fallback), fast.fallback


def test_no_config_diagnostics(project):
    env = epigram_json(project, "check")
    codes = [d["code"] for d in env["diagnostics"] if d["code"].startswith("F1") or d["code"] == "F802"]
    assert not codes, env["diagnostics"]


async def test_chat_works(epigram_app):
    async with key_client(epigram_app) as client:
        resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.status_code == 200, resp.text
