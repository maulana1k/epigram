"""`@predict`, `Prediction`, `Tensor`, `File`, `Usage.units`, `cost_usd` pricing forms, F207 at discovery and the
registry dispatch for the onnx and protocol = "http" engines."""

from __future__ import annotations

import textwrap
from pathlib import Path

import httpx
import pytest
from epigram import File, Prediction, Tensor, Usage, predict
from epigram.config import ModelConfig, load_config
from epigram.conventions.discovery import discover
from epigram.decorators import AI_ATTR
from epigram.errors import StartupError
from epigram.models.base import cost_usd
from epigram.models.http_api import HttpApiModel
from epigram.models.onnx import OnnxModel
from epigram.models.registry import ModelRegistry
from pydantic import BaseModel


class In(BaseModel):
    x: int


class Out(BaseModel):
    y: int


def test_predict_attaches_metadata_and_returns_function():
    async def post(req: In, ctx) -> Out: ...

    assert predict("clf", input=In, output=Out, max_body_bytes=10)(post) is post
    meta = getattr(post, AI_ATTR)
    assert meta["kind"] == "predict"
    assert meta["options"]["model"] == "clf" and meta["options"]["input"] is In and meta["options"]["output"] is Out
    assert meta["options"]["max_body_bytes"] == 10
    with pytest.raises(ValueError):
        predict("clf", input=In, output=Out, max_body_bytes=0)


def test_cost_usd_pricing_forms():
    usage = Usage(tokens_in=1000, tokens_out=500, units=3)
    token = ModelConfig(provider="mock", price_in_per_mtok=2.0, price_out_per_mtok=4.0)
    assert cost_usd(token, usage) == pytest.approx((1000 * 2 + 500 * 4) / 1e6)
    per_call = ModelConfig(provider="onnx", price_per_call=0.25)
    assert cost_usd(per_call, usage) == 0.25 and cost_usd(per_call, usage, calls=4) == 1.0
    per_unit = ModelConfig(provider="onnx", price_per_unit=0.01, unit="image")
    assert cost_usd(per_unit, usage) == pytest.approx(0.03)
    assert cost_usd(ModelConfig(provider="onnx"), usage) == 0.0  # no price set: free


def test_usage_units_default_and_prediction():
    assert Usage(tokens_in=1, tokens_out=2).units == 0.0
    p = Prediction(output={"a": 1}, usage=Usage(0, 0, units=2), model="m", cost_usd=0.5)
    assert p.output == {"a": 1} and p.usage.units == 2


def test_tensor_roundtrip():
    t = Tensor.of([[1.5, -2.0], [3.0, 4.25]])
    assert t.shape == (2, 2) and t.dtype == "float32" and t.tolist() == [[1.5, -2.0], [3.0, 4.25]]
    assert Tensor.of([1, 2, 3, 4], dtype="int64", shape=(2, 2)).tolist() == [[1, 2], [3, 4]]
    with pytest.raises(ValueError):
        Tensor(b"\x00", (1,), "float32")


def test_file_properties_and_repr_hide_bytes():
    f = File(b"secret-bytes", "image/png", "a.png")
    assert f.size == 12 and len(f.sha256) == 64
    assert "secret" not in repr(f)


def test_file_json_base64_in_model():
    class WithFile(BaseModel):
        image: File

    m = WithFile.model_validate_json('{"image": {"data": "aGVsbG8=", "media_type": "image/png"}}')
    assert m.image.data == b"hello" and m.image.media_type == "image/png"
    assert '"data":"aGVsbG8="' in m.model_dump_json()
    schema = WithFile.model_json_schema()
    assert schema["properties"]["image"]["type"] == "object"


def _project(tmp: Path, route: str) -> Path:
    root = tmp / "proj"
    (root / "app" / "routes").mkdir(parents=True)
    (root / "app" / "__init__.py").touch()
    (root / "app" / "routes" / "__init__.py").touch()
    (root / "epigram.toml").write_text("", encoding="utf-8")
    (root / "app" / "routes" / "clf.py").write_text(textwrap.dedent(route), encoding="utf-8")
    return root


HEADER = """
from pydantic import BaseModel
from epigram import Context, File, predict


class In(BaseModel):
    x: int


class Other(BaseModel):
    x: int


class Out(BaseModel):
    y: int
"""


@pytest.mark.parametrize(
    ("route", "detail"),
    [
        ('@predict("m", input=dict, output=Out)\nasync def post(req: In, ctx: Context) -> Out: ...',
         "is not a pydantic model or epigram.File"),
        ('@predict("m", input=In, output=dict)\nasync def post(req: In, ctx: Context) -> Out: ...',
         "output="),
        ('@predict("m", input=In, output=Out)\nasync def post(req: Other, ctx: Context) -> Out: ...',
         "differs from input=In"),
        ('@predict("m", input=In, output=Out)\nasync def post(ctx: Context) -> Out: ...',
         "no parameter annotated In"),
        ('@predict("m", input=File, output=Out)\nasync def post(req: In, ctx: Context) -> Out: ...',
         "differs from input=File"),
    ],
)
def test_f207(tmp_path, route, detail):
    root = _project(tmp_path, HEADER + "\n\n" + route + "\n")
    with pytest.raises(StartupError) as exc:
        discover(root)
    assert exc.value.diagnostic is not None and exc.value.diagnostic.code == "F207"
    assert detail in str(exc.value)


def test_predict_route_discovered(tmp_path):
    root = _project(tmp_path, HEADER + '\n\n@predict("m", input=File, output=Out)\n'
                    "async def post(req: File, ctx: Context) -> Out: ...\n")
    [spec] = discover(root).routes
    assert spec.kind == "predict" and spec.options["input"] is File


def test_registry_dispatch_onnx_and_http(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "epigram.toml").write_text(textwrap.dedent("""
        [providers.vision]
        base_url = "https://example.test/v1"
        protocol = "http"

        [models.ocr]
        provider = "vision"
        endpoint = "/ocr"
        price_per_unit = 0.01
        unit = "image"
    """), encoding="utf-8")
    config = load_config(root, "test", env={})
    reg = ModelRegistry(config, httpx.AsyncClient())
    assert isinstance(reg.get("ocr")._models[0], HttpApiModel)
    # onnx models are refused by the config check without onnxruntime (F113), so build one directly
    clf = reg._build("clf", ModelConfig(provider="onnx", path=Path("models/clf.onnx"), price_per_call=0))
    assert isinstance(clf, OnnxModel) and clf.config.path == root / "models" / "clf.onnx"
    assert clf.loaded is False  # loaded by startup()
