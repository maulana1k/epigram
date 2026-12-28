"""`@predict` through the full pipeline: auth, limits, budgets, cost, trace, records, media.

Hosted models use the generic `protocol = "http"` adapter against `httpx.MockTransport` and the hand-written
recordings in tests/recordings; the ONNX test loads the real engine and fixture model and is skipped without the
onnxruntime wheel. Real SQLite and real event-log files. Personal data is synthetic only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from _harness import PipelineHarness, read_events, write_app
from epigram.config import load_config
from epigram.errors import CoreError, StartupError
from epigram.models.registry import ModelRegistry
from starlette.testclient import TestClient

REC = Path(__file__).resolve().parents[1] / "recordings"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "onnx"
EMAIL = "user@example.com"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64)) * 4

TOML = """
[providers.vision]
base_url = "https://example.test/v1"
protocol = "http"
api_key_env = "VISION_KEY"

[models.ocr]
provider = "vision"
endpoint = "/ocr"
price_per_unit = 0.01
unit = "image"
units_field = "usage.images"
fallback = ["ocr_backup"]

[models.ocr_backup]
provider = "vision"
endpoint = "/ocr2"
price_per_call = 0.5

[models.scan]
provider = "vision"
endpoint = "/scan"
request = "raw"
price_per_call = 0.002

[models.fast]
provider = "mock"
price_in_per_mtok = 1.0
price_out_per_mtok = 2.0

[limits.default]
requests_per_min = 1000
tokens_per_min = 1000000
budget_usd_per_day = 100.0

[limits.tight]
requests_per_min = 1

[limits.poor]
budget_usd_per_day = 0.52
"""

OCR_ROUTE = """
from pydantic import BaseModel
from epigram import Context, predict


class OcrIn(BaseModel):
    image_url: str
    note: str = ""


class OcrOut(BaseModel):
    text: str


@predict("ocr", input=OcrIn, output=OcrOut)
async def post(req: OcrIn, ctx: Context) -> OcrOut:
    return await ctx.model.predict(req.model_dump())
"""

SCAN_ROUTE = """
from pydantic import BaseModel
from epigram import Context, File, predict


class ScanOut(BaseModel):
    text: str


@predict("scan", input=File, output=ScanOut, max_body_bytes=4096)
async def post(req: File, ctx: Context) -> ScanOut:
    pred = await ctx.model.predict(req)
    return ScanOut(text=pred.output["text"])
"""

EMBEDDED_FILE_ROUTE = """
from pydantic import BaseModel
from epigram import Context, File, predict


class In(BaseModel):
    image: File
    lang: str = "en"


class Out(BaseModel):
    size: int
    media_type: str


@predict("scan", input=In, output=Out)
async def post(req: In, ctx: Context) -> Out:
    await ctx.model.predict(req.image)
    return Out(size=req.image.size, media_type=req.image.media_type)
"""

LLM_ROUTE = """
from pydantic import BaseModel
from epigram import Context, predict


class In(BaseModel):
    x: int


class Out(BaseModel):
    y: int


@predict("fast", input=In, output=Out)
async def post(req: In, ctx: Context) -> Out:
    await ctx.model.predict({"x": req.x})
    return Out(y=1)
"""

PLAIN_ROUTE = """
from epigram import Context


async def get(ctx: Context):
    pred = await ctx.models["scan"].predict(__import__("epigram").File(b"abc", "image/png"))
    return {"text": pred.output["text"], "cost": pred.cost_usd}
"""

BAD_OUTPUT_ROUTE = """
from pydantic import BaseModel
from epigram import Context, predict


class In(BaseModel):
    image_url: str


class Out(BaseModel):
    label: str


@predict("ocr", input=In, output=Out)
async def post(req: In, ctx: Context) -> Out:
    return await ctx.model.predict(req.model_dump())
"""


def ok_json(body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "application/json"}, content=json.dumps(body).encode())


def recording(name: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, headers={"content-type": "application/json"}, content=(REC / name).read_bytes())


class Upstream:
    """MockTransport handler: per-path responses, every request kept."""

    def __init__(self, routes: dict[str, Any]):
        self.routes = routes
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        resp = self.routes[request.url.path]
        return resp(request) if callable(resp) else resp


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("VISION_KEY", "test-key-not-real")


def app(tmp_path: Path, routes: dict[str, str], toml: str = TOML, **storage: str) -> PipelineHarness:
    extra = ""
    if storage:
        extra = "\n[storage]\n" + "".join(f'{k} = "{v}"\n' for k, v in storage.items())
    files = {f"app/routes/{k}.py": v for k, v in routes.items()}
    return PipelineHarness(write_app(tmp_path / "proj", toml + extra, files))


def connect(h: PipelineHarness, client: TestClient, upstream: Upstream) -> None:
    h.http._transport = httpx.MockTransport(upstream)


def records(h: PipelineHarness) -> list[dict[str, Any]]:
    return read_events(h.root)


def all_data_bytes(root: Path) -> bytes:
    return b"".join(p.read_bytes() for p in (root / "epigram-data").rglob("*") if p.is_file())


def test_per_unit_cost_from_units_field(tmp_path):
    h = app(tmp_path, {"ocr": OCR_ROUTE})
    up = Upstream({"/v1/ocr": recording("http_api_ocr_ok.json")})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        r = c.post("/ocr", json={"image_url": "https://example.test/a.png"}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"output", "usage", "cost_usd", "request_id"}
        assert body["output"] == {"text": "INVOICE 0001\nTotal: 10.00"}
        assert body["usage"]["units"] == 3.0
        assert body["cost_usd"] == pytest.approx(0.03)
        assert body["request_id"] == r.headers["x-request-id"]
    rec = records(h)[-1]
    assert rec["model"] == "ocr" and rec["units"] == 3.0 and rec["cost_usd"] == pytest.approx(0.03)
    names = [s["name"] for s in rec["trace"]["spans"]]
    for step in ("epigram.request", "epigram.auth", "epigram.body", "epigram.limits", "epigram.budget", "epigram.handler",
                 "epigram.model", "epigram.account"):
        assert step in names, names
    assert up.seen[0].headers["authorization"] == "Bearer test-key-not-real"


def test_usage_row_has_units_and_cost(tmp_path):
    h = app(tmp_path, {"ocr": OCR_ROUTE})
    up = Upstream({"/v1/ocr": recording("http_api_ocr_ok.json")})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        for _ in range(2):
            assert c.post("/ocr", json={"image_url": "u"}, headers={"Authorization": f"Bearer {key}"}).status_code == 200
    import sqlite3

    con = sqlite3.connect(h.root / "epigram-data" / "metadata.db")
    row = con.execute("SELECT model, requests, units, cost_usd FROM usage_daily WHERE route = '/ocr'").fetchone()
    con.close()
    assert row[0] == "ocr" and row[1] == 2 and row[2] == pytest.approx(6.0) and row[3] == pytest.approx(0.06)


def test_per_call_cost_recorded(tmp_path):
    h = app(tmp_path, {"scan": SCAN_ROUTE})
    up = Upstream({"/v1/scan": ok_json({"text": "hello"})})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        r = c.post("/scan", content=PNG, headers={"Authorization": f"Bearer {key}", "Content-Type": "image/png"})
        assert r.status_code == 200, r.text
        assert r.json()["output"] == {"text": "hello"}
        assert r.json()["cost_usd"] == pytest.approx(0.002)
    import sqlite3

    con = sqlite3.connect(h.root / "epigram-data" / "metadata.db")
    cost = con.execute("SELECT cost_usd FROM usage_daily WHERE route = '/scan'").fetchone()[0]
    con.close()
    assert cost == pytest.approx(0.002)
    rec = records(h)[-1]
    assert rec["model"] == "scan" and rec["cost_usd"] == pytest.approx(0.002) and rec["status"] == 200
    # the raw body reached the upstream with its media type
    assert up.seen[0].content == PNG and up.seen[0].headers["content-type"] == "image/png"


def test_per_unit_model_reserves_max_units_per_call(tmp_path):
    """A per-unit price reserves `max_units_per_call` units before the call, so the budget holds (it reserved $0)."""
    toml = TOML.replace('fallback = ["ocr_backup"]\n', "max_units_per_call = 60\n")  # 60 x $0.01 = $0.60 > $0.52
    h = app(tmp_path, {"ocr": OCR_ROUTE}, toml=toml)
    up = Upstream({"/v1/ocr": recording("http_api_ocr_ok.json")})
    with TestClient(h.app) as c:
        connect(h, c, up)
        poor = {"Authorization": f"Bearer {h.key(c, limits='poor')}"}
        r = c.post("/ocr", json={"image_url": "u"}, headers=poor)
        assert r.status_code == 402 and r.json()["error"]["code"] == "budget_exceeded"
        assert "$0.6000" in r.json()["error"]["message"]
        assert up.seen == []  # refused before the upstream call
        ok = {"Authorization": f"Bearer {h.key(c)}"}
        assert c.post("/ocr", json={"image_url": "u"}, headers=ok).status_code == 200
        assert len(up.seen) == 1


def test_raw_media_body_logged_as_meta(tmp_path):
    h = app(tmp_path, {"scan": SCAN_ROUTE})
    up = Upstream({"/v1/scan": ok_json({"text": "hello"})})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        r = c.post("/scan", content=PNG, headers={"Authorization": f"Bearer {key}", "Content-Type": "image/png"})
        assert r.status_code == 200, r.text
    rec = records(h)[-1]
    meta = {"media_type": "image/png", "size": len(PNG), "sha256": hashlib.sha256(PNG).hexdigest()}
    assert rec["media"] == [meta]
    assert rec["input"] == meta
    data = all_data_bytes(h.root)
    assert PNG not in data and base64.b64encode(PNG) not in data


def test_log_media_off_keeps_nothing(tmp_path):
    h = app(tmp_path, {"scan": SCAN_ROUTE}, log_media="off")
    up = Upstream({"/v1/scan": ok_json({"text": "hello"})})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        r = c.post("/scan", content=PNG, headers={"Authorization": f"Bearer {key}", "Content-Type": "image/png"})
        assert r.status_code == 200
    rec = records(h)[-1]
    assert "media" not in rec and rec["input"] is None
    assert hashlib.sha256(PNG).hexdigest().encode() not in all_data_bytes(h.root)


def test_base64_file_in_json_body(tmp_path):
    h = app(tmp_path, {"scan": SCAN_ROUTE, "embedded": EMBEDDED_FILE_ROUTE})
    up = Upstream({"/v1/scan": ok_json({"text": "hello"})})
    b64 = base64.b64encode(PNG).decode()
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        auth = {"Authorization": f"Bearer {key}"}
        r = c.post("/scan", json={"data": b64, "media_type": "image/png", "name": "a.png"}, headers=auth)
        assert r.status_code == 200, r.text
        assert up.seen[-1].content == PNG
        r = c.post("/embedded", json={"image": {"data": b64, "media_type": "image/png"}}, headers=auth)
        assert r.status_code == 200, r.text
        assert r.json()["output"] == {"size": len(PNG), "media_type": "image/png"}
        bad = c.post("/embedded", json={"image": {"data": "!!not base64", "media_type": "image/png"}}, headers=auth)
        assert bad.status_code == 422 and bad.json()["error"]["code"] == "invalid_request"
    rec = records(h)[-1 - 1]
    assert rec["input"] == {"image": _meta(PNG), "lang": "en"} and rec["media"] == [_meta(PNG)]
    assert base64.b64encode(PNG) not in all_data_bytes(h.root)


def _meta(data: bytes, media_type: str = "image/png") -> dict[str, Any]:
    return {"media_type": media_type, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def test_unsupported_media_415(tmp_path):
    h = app(tmp_path, {"ocr": OCR_ROUTE, "scan": SCAN_ROUTE})
    up = Upstream({"/v1/scan": ok_json({"text": "hello"}), "/v1/ocr": recording("http_api_ocr_ok.json")})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        auth = {"Authorization": f"Bearer {key}"}
        r = c.post("/ocr", content=b"image_url=x", headers={**auth, "Content-Type": "application/x-www-form-urlencoded"})
        assert r.status_code == 415 and r.json()["error"]["code"] == "unsupported_media_type"
        r = c.post("/scan", content=b"--b\r\n", headers={**auth, "Content-Type": "multipart/form-data; boundary=b"})
        assert r.status_code == 415 and r.json()["error"]["code"] == "unsupported_media_type"
        r = c.post("/scan", content=PNG, headers=auth)  # no Content-Type: the media type is unknown
        assert r.status_code == 415
    assert up.seen == []
    assert [x["error_code"] for x in records(h)] == ["unsupported_media_type"] * 3


def test_max_body_bytes_per_route(tmp_path):
    h = app(tmp_path, {"scan": SCAN_ROUTE})
    up = Upstream({"/v1/scan": ok_json({"text": "hello"})})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        r = c.post("/scan", content=b"x" * 5000, headers={"Authorization": f"Bearer {key}", "Content-Type": "image/png"})
        assert r.status_code == 422 and "4096" in r.json()["error"]["message"]
    assert up.seen == []


def test_http_adapter_retry_and_fallback(tmp_path):
    h = app(tmp_path, {"ocr": OCR_ROUTE})
    up = Upstream({"/v1/ocr": recording("http_api_error_503.json", 503), "/v1/ocr2": ok_json({"text": "from backup"})})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        r = c.post("/ocr", json={"image_url": "u"}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200, r.text
        assert r.json()["output"] == {"text": "from backup"}
        assert r.json()["cost_usd"] == pytest.approx(0.5)  # priced by the model that served it (per call)
    assert [q.url.path for q in up.seen] == ["/v1/ocr", "/v1/ocr2"]
    rec = records(h)[-1]
    assert rec["model"] == "ocr_backup"
    spans = [s for s in rec["trace"]["spans"] if s["name"] == "epigram.model"]
    assert [(s["attrs"]["model"], s["attrs"]["outcome"]) for s in spans] == [("ocr", "error"), ("ocr_backup", "ok")]


def test_chain_exhausted_503_no_cost(tmp_path):
    h = app(tmp_path, {"ocr": OCR_ROUTE})
    fail = recording("http_api_error_503.json", 503)
    up = Upstream({"/v1/ocr": fail, "/v1/ocr2": recording("http_api_error_503.json", 503)})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        r = c.post("/ocr", json={"image_url": "u"}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 503 and r.json()["error"]["code"] == "upstream_unavailable"
    rec = records(h)[-1]
    assert rec["cost_usd"] == 0.0 and rec["model"] is None


def test_output_validated_against_schema(tmp_path):
    h = app(tmp_path, {"ocr": BAD_OUTPUT_ROUTE})
    up = Upstream({"/v1/ocr": recording("http_api_ocr_ok.json")})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        r = c.post("/ocr", json={"image_url": "u"}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 500 and r.json()["error"]["code"] == "internal"
    rec = records(h)[-1]
    assert rec["cost_usd"] == pytest.approx(0.03)  # the model call happened and is paid for


def test_auth_limits_budget_apply(tmp_path):
    h = app(tmp_path, {"ocr": OCR_ROUTE})
    up = Upstream({"/v1/ocr": recording("http_api_ocr_ok.json")})
    with TestClient(h.app) as c:
        connect(h, c, up)
        assert c.post("/ocr", json={"image_url": "u"}).status_code == 401
        tight = h.key(c, limits="tight")
        auth = {"Authorization": f"Bearer {tight}"}
        assert c.post("/ocr", json={"image_url": "u"}, headers=auth).status_code == 200
        r = c.post("/ocr", json={"image_url": "u"}, headers=auth)
        assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited"
        poor = h.key(c, limits="poor")
        auth = {"Authorization": f"Bearer {poor}"}
        # reserves $0.50 (ocr_backup's per-call price, the chain's worst case); 0.03 spent, then 0.53 > 0.52
        assert c.post("/ocr", json={"image_url": "u"}, headers=auth).status_code == 200
        r = c.post("/ocr", json={"image_url": "u"}, headers=auth)
        assert r.status_code == 402 and r.json()["error"]["code"] == "budget_exceeded"
    assert len(up.seen) == 2


def test_redacted_input_and_output(tmp_path):
    h = app(tmp_path, {"ocr": OCR_ROUTE})
    up = Upstream({"/v1/ocr": ok_json({"text": f"mail {EMAIL}"})})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        r = c.post("/ocr", json={"image_url": "u", "note": f"contact {EMAIL}"}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200
    rec = records(h)[-1]
    assert rec["input"] == {"image_url": "u", "note": "contact <EMAIL>"}
    assert rec["output"] == {"text": "mail <EMAIL>"}
    assert rec["pii"] == {"email": 2}
    assert EMAIL.encode() not in all_data_bytes(h.root)


def test_llm_model_predict_is_f404(tmp_path, caplog):
    h = app(tmp_path, {"llm": LLM_ROUTE})
    with TestClient(h.app) as c:
        key = h.key(c)
        with caplog.at_level(logging.ERROR, logger="epigram.pipeline"):
            r = c.post("/llm", json={"x": 1}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 500 and r.json()["error"]["code"] == "internal"
    assert "F404" in caplog.text


def test_ctx_models_predict_on_plain_route_is_metered(tmp_path):
    h = app(tmp_path, {"plain": PLAIN_ROUTE})
    up = Upstream({"/v1/scan": ok_json({"text": "hello"})})
    with TestClient(h.app) as c:
        connect(h, c, up)
        key = h.key(c)
        r = c.get("/plain", headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200, r.text
        assert r.json() == {"text": "hello", "cost": pytest.approx(0.002)}
    import sqlite3

    con = sqlite3.connect(h.root / "epigram-data" / "metadata.db")
    row = con.execute("SELECT model, cost_usd FROM usage_daily WHERE route = '/plain'").fetchone()
    con.close()
    assert row[0] == "scan" and row[1] == pytest.approx(0.002)


PY_TOML = """
[models.churn]
provider = "python"
entry = "app.ml.scorer:Scorer"
price_per_call = 0.001
max_wait_ms = 1.0

[limits.default]
requests_per_min = 1000
budget_usd_per_day = 100.0
"""

PY_ROUTE = """
from pydantic import BaseModel
from epigram import Context, predict


class In(BaseModel):
    x: int | str


class Out(BaseModel):
    y: int


@predict("churn", input=In, output=Out)
async def post(req: In, ctx: Context) -> Out:
    pred = await ctx.model.predict(req.x)
    return Out(y=pred.output["y"])
"""


def test_python_runner_crash_restarts(tmp_path):
    """A worker that dies mid-predict fails the request with 503 upstream_unavailable (no cost); the runner restarts
    the worker and the next request is served and priced through the full pipeline."""
    import shutil
    import time

    root = write_app(tmp_path / "proj", PY_TOML, {"app/routes/score.py": PY_ROUTE})
    shutil.copytree(Path(__file__).resolve().parents[1] / "fixtures" / "ml" / "app" / "ml", root / "app" / "ml")
    h = PipelineHarness(root)
    try:
        with TestClient(h.app) as c:
            key = h.key(c)
            auth = {"Authorization": f"Bearer {key}"}
            r = c.post("/score", json={"x": 4}, headers=auth)
            assert r.status_code == 200, r.text
            assert r.json()["output"] == {"y": 8} and r.json()["cost_usd"] == pytest.approx(0.001)
            model = h.registry.get("churn")._models[0]
            (pid,) = model.worker_pids()
            r = c.post("/score", json={"x": "exit"}, headers=auth)  # the fixture class calls os._exit in predict
            assert r.status_code == 503 and r.json()["error"]["code"] == "upstream_unavailable"
            deadline = time.monotonic() + 15
            while not (model.stats()["restarts"] == 1 and len(model.worker_pids()) == 1):
                assert time.monotonic() < deadline, "worker not restarted"
                time.sleep(0.05)
            assert model.worker_pids() != [pid]
            r = c.post("/score", json={"x": 5}, headers=auth)
            assert r.status_code == 200 and r.json()["output"] == {"y": 10}
    finally:
        for n in [n for n in sys.modules if n == "app" or n.startswith("app.")]:
            del sys.modules[n]
    recs = records(h)
    assert [x["status"] for x in recs] == [200, 503, 200]
    assert [x["cost_usd"] for x in recs] == [pytest.approx(0.001), 0.0, pytest.approx(0.001)]
    assert recs[1]["model"] is None and recs[2]["model"] == "churn"


def test_python_provider_without_runner_is_a_startup_error(tmp_path, monkeypatch):
    root = write_app(tmp_path / "proj", '[models.churn]\nprovider = "python"\nentry = "app.ml.churn:Churn"\n'
                     "price_per_call = 0\n", {})
    config = load_config(root, "test", env={})
    monkeypatch.setitem(sys.modules, "epigram.models.pyrunner", None)  # as if the module were missing
    with pytest.raises(StartupError, match="Python model runner"):
        ModelRegistry(config, httpx.AsyncClient())


def _ort_available() -> bool:
    from epigram.models.onnx import find_library

    try:
        find_library()
    except CoreError:
        return False
    return True


ONNX_TOML = """
[models.clf]
provider = "onnx"
path = "clf.onnx"
price_per_call = 0.001
threads = 1

[limits.default]
requests_per_min = 1000
budget_usd_per_day = 100.0
"""

ONNX_ROUTE = """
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
"""


@pytest.mark.skipif(not _ort_available(), reason="onnxruntime wheel not installed (pip install epigram[onnx])")
def test_onnx_route_end_to_end(tmp_path):
    root = write_app(tmp_path / "proj", ONNX_TOML, {"app/routes/classify.py": ONNX_ROUTE})
    (root / "clf.onnx").write_bytes((FIXTURES / "tiny_mlp.onnx").read_bytes())
    h = PipelineHarness(root)
    with TestClient(h.app) as c:
        key = h.key(c)
        r = c.post("/classify", json={"x": [0.5, -1.0, 0.25, 2.0]}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200, r.text
        assert len(r.json()["output"]["y"]) == 3
        assert r.json()["cost_usd"] == pytest.approx(0.001) and r.json()["usage"]["units"] == 1.0
    rec = records(h)[-1]
    assert rec["model"] == "clf" and any(s["name"] == "epigram.model" for s in rec["trace"]["spans"])
