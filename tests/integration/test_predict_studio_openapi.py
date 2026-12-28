"""OpenAPI for @predict routes, Studio form data for predict routes, the per-model performance endpoint."""

from __future__ import annotations

import json
from pathlib import Path

from _harness import BASE_TOML, CHAT_ROUTE, chat_body, studio_js, write_app
from epigram import Epigram
from epigram.openapi import openapi_document
from starlette.testclient import TestClient

LOOPBACK = ("127.0.0.1", 50000)
STUDIO = {"X-Epigram-Studio": "1"}

TOML = BASE_TOML + """
[providers.vision]
base_url = "https://example.test/v1"
protocol = "http"
api_key_env = "VISION_KEY"

[models.ocr]
provider = "vision"
endpoint = "/ocr"
price_per_unit = 0.01
unit = "image"

[models.scan]
provider = "vision"
endpoint = "/scan"
request = "raw"
price_per_call = 0.002
"""

JSON_ROUTE = """
from typing import Literal
from pydantic import BaseModel, Field
from epigram import Context, File, predict


class Options(BaseModel):
    lang: Literal["en", "id"] = "en"


class OcrIn(BaseModel):
    image: File
    note: str = ""
    pages: int = Field(default=1, ge=1)
    options: Options = Options()


class OcrOut(BaseModel):
    text: str


@predict("ocr", input=OcrIn, output=OcrOut)
async def post(req: OcrIn, ctx: Context) -> OcrOut:
    \"\"\"Read text from an image.\"\"\"
    return OcrOut(text="x")
"""

FILE_ROUTE = """
from pydantic import BaseModel
from epigram import Context, File, predict


class ScanOut(BaseModel):
    text: str


@predict("scan", input=File, output=ScanOut, max_body_bytes=4096)
async def post(req: File, ctx: Context) -> ScanOut:
    return ScanOut(text="x")
"""


def make_app(tmp_path: Path) -> Epigram:
    root = write_app(tmp_path / "proj", TOML, {
        "app/routes/ocr.py": JSON_ROUTE, "app/routes/scan.py": FILE_ROUTE, "app/routes/chat.py": CHAT_ROUTE})
    return Epigram(root, profile="dev")


def test_openapi_predict_routes_do_not_raise(tmp_path):
    app = make_app(tmp_path)
    doc = openapi_document(app)
    ocr = doc["paths"]["/ocr"]["post"]
    assert ocr["x-epigram-kind"] == "predict" and ocr["x-epigram-model"] == "ocr" and ocr["x-epigram-input"] == "json"
    assert ocr["summary"] == "Read text from an image."
    assert ocr["requestBody"]["content"] == {"application/json": {"schema": {"$ref": "#/components/schemas/OcrIn"}}}
    schemas = doc["components"]["schemas"]
    props = schemas["OcrIn"]["properties"]
    assert props["image"]["type"] == "object" and set(props["image"]["properties"]) == {"data", "media_type", "name"}
    assert props["pages"]["minimum"] == 1 and schemas["OcrIn"]["required"] == ["image"]
    ok = ocr["responses"]["200"]["content"]["application/json"]["schema"]
    assert ok["required"] == ["output", "usage", "cost_usd", "request_id"]
    assert ok["properties"]["output"] == {"$ref": "#/components/schemas/OcrOut"}
    assert ok["properties"]["usage"] == {"$ref": "#/components/schemas/PredictUsage"}
    assert schemas["PredictUsage"]["properties"]["units"]["type"] == "number"
    assert "415" in ocr["responses"] and "`unsupported_media_type`" in ocr["responses"]["415"]["description"]
    assert {"401", "402", "422", "429", "503", "504"} <= set(ocr["responses"])
    assert "unsupported_media_type" in schemas["Error"]["properties"]["error"]["properties"]["code"]["enum"]


def test_openapi_file_route_has_raw_media_bodies(tmp_path):
    doc = openapi_document(make_app(tmp_path))
    scan = doc["paths"]["/scan"]["post"]
    assert scan["x-epigram-input"] == "file" and scan["x-epigram-max-body-bytes"] == 4096
    content = scan["requestBody"]["content"]
    assert content["application/octet-stream"]["schema"] == {"type": "string", "format": "binary"}
    assert {"image/*", "audio/*", "video/*"} <= set(content)
    assert content["application/json"]["schema"] == {"$ref": "#/components/schemas/File"}
    assert doc["components"]["schemas"]["File"]["properties"]["data"]["contentEncoding"] == "base64"
    assert "multipart" in scan["requestBody"]["description"]
    assert "415" in scan["responses"]


def test_openapi_refs_resolve_and_is_deterministic(tmp_path):
    app = make_app(tmp_path)
    doc = openapi_document(app)
    text = json.dumps(doc)
    for name in {part.split('"')[0] for part in text.split("#/components/schemas/")[1:]}:
        assert name in doc["components"]["schemas"], name
    assert json.dumps(openapi_document(app)) == text


def test_openapi_json_endpoint_with_predict(tmp_path):
    with TestClient(make_app(tmp_path).asgi(), client=LOOPBACK, base_url="http://localhost") as c:
        r = c.get("/openapi.json")
        assert r.status_code == 200
        assert "/ocr" in r.json()["paths"] and "/scan" in r.json()["paths"]


def test_studio_routes_carry_predict_form_data(tmp_path):
    with TestClient(make_app(tmp_path).asgi(), client=LOOPBACK, base_url="http://localhost") as c:
        rows = {r["path"]: r for r in c.get("/_epigram/api/routes").json()["routes"]}
        ocr, scan = rows["/ocr"], rows["/scan"]
        assert ocr["kind"] == "predict" and ocr["input_kind"] == "json" and ocr["models"] == ["ocr"]
        schema = ocr["input_schema"]
        assert schema["required"] == ["image"] and "Options" in schema["$defs"] and "File" not in schema["$defs"]
        assert set(schema["properties"]["image"]["properties"]) == {"data", "media_type", "name"}
        assert ocr["output_schema"]["properties"]["text"]["type"] == "string"
        assert scan["input_kind"] == "file" and "input_schema" not in scan and scan["max_body_bytes"] == 4096
        assert "input_schema" not in rows["/chat"]
        js = studio_js(c)
        assert "predictForm" in js and 'perf: "models"' in js  # Performance is merged into Models; old links redirect


def test_studio_perf_reports_model_latency(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app.asgi(), client=LOOPBACK, base_url="http://localhost") as c:
        before = {m["model"]: m for m in c.get("/_epigram/api/perf").json()["models"]}
        assert set(before) >= {"fast", "ocr", "scan"} and before["fast"]["latency"] is None
        r = c.post("/chat", json=chat_body("hi", stream=False), headers={"Authorization": f"Bearer {app.dev_key}"})
        assert r.status_code == 200, r.text
        after = {m["model"]: m for m in c.get("/_epigram/api/perf").json()["models"]}
        lat = after["fast"]["latency"]
        assert lat["count"] == 1 and lat["mean_ms"] > 0 and lat["p50_ms"] is not None and lat["p95_ms"] >= lat["p50_ms"]
        assert after["fast"]["tokens_in"] > 0 and after["fast"]["outcomes"]
        assert after["fast"]["stats"] is None  # a mock model has no engine stats
        assert c.get("/_epigram/api/perf").status_code == 200


def test_studio_perf_is_loopback_only(tmp_path):
    with TestClient(make_app(tmp_path).asgi(), client=("203.0.113.9", 50000)) as c:
        assert c.get("/_epigram/api/perf").status_code == 404
