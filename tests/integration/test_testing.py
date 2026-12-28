"""epigram.testing helpers (fixtures run by pytest's anyio plugin, plus the plain async helpers)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from _harness import BASE_TOML, CHAT_ROUTE, write_app
from epigram import Delta, StartupError
from epigram.testing import find_project_root, make_client, make_mock, running_app

pytestmark = pytest.mark.anyio


@pytest.fixture
def epigram_root(tmp_path: Path) -> Path:  # overrides the default lookup (documented way to point at a project)
    return write_app(tmp_path / "proj", BASE_TOML, {"app/routes/chat.py": CHAT_ROUTE})


async def test_client_calls_app_with_admin_key(client, epigram_app):
    assert epigram_app.config.profile == "test"
    resp = await client.get("/metrics")  # admin scope only
    assert resp.status_code == 200
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.status_code == 200 and resp.json()["text"] == "Hello from mock"


async def test_mock_model_scripts_stream(client, mock_model):
    mock_model("fast", ["Hel", "lo"])
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}]})
    events = [b for b in resp.text.split("\n\n") if b.strip()]
    text = "".join(json.loads(b.split("data: ", 1)[1])["text"] for b in events if b.startswith("event: delta"))
    assert text == "Hello" and events[-1].startswith("event: done")


async def test_mock_model_failure_falls_back(client, mock_model):
    from epigram.errors import UpstreamError

    mock_model("fast", fail=UpstreamError("boom", retryable=True))  # BASE_TOML falls back to "backup"
    resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.status_code == 200 and resp.json()["text"] == "Hello from mock"


async def test_mock_model_unknown_name(epigram_app):
    with pytest.raises(StartupError, match="unknown model"):
        make_mock(epigram_app, "nope", ["x"])


async def test_data_dir_is_temporary(epigram_app, epigram_root):
    assert not (epigram_root / "epigram-data").exists()
    assert epigram_app.config.storage.path != epigram_root / "epigram-data"


def test_running_app_helpers_work_without_pytest_fixtures(tmp_path):
    root = write_app(tmp_path / "plain", BASE_TOML, {"app/routes/chat.py": CHAT_ROUTE})

    async def go() -> str:
        async with running_app(root, data_dir=tmp_path / "d") as app:
            make_mock(app, "fast", [Delta(text="ok"), Delta(finish_reason="stop")])
            async with make_client(app) as c:
                return (await c.post("/chat", json={"messages": [{"role": "user", "content": "x"}], "stream": False})).json()["text"]

    assert asyncio.run(go()) == "ok"
    assert not (root / "epigram-data").exists()


def test_find_project_root(tmp_path):
    (tmp_path / "epigram.toml").write_text("")
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    assert find_project_root(deep) == tmp_path
    with pytest.raises(StartupError, match="epigram.toml"):
        find_project_root(Path("/"))


# Decision R5: tests cannot spend money. A hosted model whose host is not loopback; nothing is ever sent to it.
HOSTED_TOML = """
[providers.paid]
base_url = "https://example.test/v1"

[models.fast]
provider = "paid"
name = "<model-id>"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
fallback = ["backup"]

[models.backup]
provider = "mock"
price_in_per_mtok = 0
price_out_per_mtok = 0
"""


def _hosted_root(tmp_path: Path) -> Path:
    return write_app(tmp_path / "hosted", HOSTED_TOML, {"app/routes/chat.py": CHAT_ROUTE})


async def test_hosted_call_blocked_with_f606(tmp_path):
    from epigram.models._client import HostedGateTransport
    from epigram.models._http import HOSTED_GATE

    assert HOSTED_GATE.armed and not HOSTED_GATE.allowed  # the plugin armed the gate for this unmarked test
    async with running_app(_hosted_root(tmp_path), data_dir=tmp_path / "d") as app, make_client(app) as client:
        assert isinstance(app.http._transport, HostedGateTransport)
        resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    err = resp.json()["error"]
    assert resp.status_code == 503 and err["code"] == "upstream_unavailable"
    assert err["message"].startswith("F606: hosted model call to https://example.test blocked")  # no fallback tried


async def test_no_http_client_without_a_hosted_model(tmp_path):
    """Loading the certificates costs about 5 MB, so an app whose models are all local has no client."""
    toml = "[models.fast]\nprovider = \"mock\"\nprice_in_per_mtok = 0\nprice_out_per_mtok = 0\n"
    root = write_app(tmp_path / "local", toml, {"app/routes/chat.py": CHAT_ROUTE})
    async with running_app(root, data_dir=tmp_path / "d") as app, make_client(app) as client:
        assert app.http is None
        resp = await client.post("/chat", json={"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert resp.status_code == 200


@pytest.mark.allow_hosted
async def test_allow_hosted_marker_opens_the_gate():
    from epigram.models._http import HOSTED_GATE

    assert HOSTED_GATE.armed and HOSTED_GATE.allowed


async def test_running_app_allow_hosted_and_restore(tmp_path):
    from epigram.models._http import HOSTED_GATE

    async with running_app(_hosted_root(tmp_path), data_dir=tmp_path / "d", allow_hosted=True):
        assert HOSTED_GATE.allowed
    assert not HOSTED_GATE.allowed  # back to the test's state


async def test_gate_transport_lets_loopback_and_allowed_calls_through():
    import httpx
    from epigram.models._client import HostedGateTransport
    from epigram.models._http import HostedCallBlocked, hosted_calls

    seen: list[str] = []

    def ok(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=HostedGateTransport(httpx.MockTransport(ok))) as http:
        for url in ("http://127.0.0.1:8080/v1", "http://localhost/v1", "http://[::1]/v1"):
            assert (await http.get(url)).status_code == 200
        with pytest.raises(HostedCallBlocked):
            await http.get("https://api.example.test/v1")
        with hosted_calls(True):
            assert (await http.get("https://api.example.test/v1")).status_code == 200
    assert len(seen) == 4


# A model with a canary: with weight 1.0 every test tenant lands on it (in a project this happens for `canary_weight`
# of runs), so `mock_model` of the model must cover the canary too.
CANARY_TOML = """
[models.fast]
provider = "mock"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0
canary = "fast_next"
canary_weight = 1.0

[models.fast_next]
provider = "mock"
price_in_per_mtok = 3.0
price_out_per_mtok = 4.0
"""


async def _chat_text(app) -> str:
    async with make_client(app) as c:
        resp = await c.post("/chat", json={"messages": [{"role": "user", "content": "x"}], "stream": False})
    assert resp.status_code == 200, resp.text
    return resp.json()["text"]


@pytest.mark.parametrize(
    ("mocks", "expected"),
    [
        ([("fast", "scripted")], "scripted"),
        ([("fast", "first"), ("fast", "second")], "second"),
        ([("fast_next", "canary"), ("fast", "model")], "canary"),
        ([("fast", "model"), ("fast_next", "canary")], "canary"),
    ],
)
async def test_mock_model_covers_the_canary(tmp_path, mocks, expected):
    root = write_app(tmp_path / "canary", CANARY_TOML, {"app/routes/chat.py": CHAT_ROUTE})
    async with running_app(root, data_dir=tmp_path / "d") as app:
        for name, text in mocks:
            make_mock(app, name, [text])
        assert await _chat_text(app) == expected
