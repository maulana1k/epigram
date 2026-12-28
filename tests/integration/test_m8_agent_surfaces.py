"""M8 agent surfaces: `epigram generate predict` (CLI and the `epigram_generate` MCP tool) and the `epigram_models` MCP
tool. The generated ONNX route is served through the real pipeline with the fixture model (skipped without the
onnxruntime wheel). Real SQLite and event-log files; no network.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _harness import PipelineHarness, write_app
from epigram.cli._common import CliError
from epigram.cli.cmd_generate import plan_predict
from epigram.errors import CoreError
from epigram.mcp import tools
from starlette.testclient import TestClient

# These projects declare an ONNX model; without the onnxruntime wheel their config is invalid (F113).
pytestmark = pytest.mark.skipif(importlib.util.find_spec("onnxruntime") is None, reason="needs epigram[onnx]")

EPIGRAM = str(Path(sys.executable).parent / "epigram")
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "onnx"

TOML = """
edition = "2026"

[providers.vision]
base_url = "https://example.test/v1"
protocol = "http"
api_key_env = "VISION_KEY"

[models.fast]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0

[models.clf]
provider = "onnx"
path = "models/clf.onnx"
price_per_call = 0.001
threads = 1

[models.scorer]
provider = "python"
entry = "app.ml.scorer:Scorer"
pool = "thread"
price_per_call = 0.002

[models.ocr]
provider = "vision"
endpoint = "/ocr"
price_per_unit = 0.01
unit = "image"

[limits.default]
requests_per_min = 1000
budget_usd_per_day = 100.0
"""

SCORER = """
class Scorer:
    def load(self, config: dict) -> None:
        pass

    def predict(self, batch: list) -> list:
        return [{"label": item["text"].upper()} for item in batch]
"""


def _ort_available() -> bool:
    from epigram.models.onnx import find_library

    try:
        find_library()
    except CoreError:
        return False
    return True


needs_ort = pytest.mark.skipif(not _ort_available(), reason="onnxruntime wheel not installed (pip install epigram[onnx])")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = write_app(tmp_path / "proj", TOML, {"app/ml/__init__.py": "", "app/ml/scorer.py": SCORER})
    (r / "models").mkdir()
    (r / "models/clf.onnx").write_bytes((FIXTURES / "tiny_mlp.onnx").read_bytes())
    return r


@needs_ort
def test_generate_predict_onnx_route_serves(root):
    target, text, data = plan_predict(root, "classify")
    assert data == {"file": "app/routes/classify.py", "method": "POST", "path": "/classify", "kind": "predict",
                    "model": "clf", "model_kind": "onnx"}
    assert '"x": Tensor.of([req.x], dtype="float32")' in text and 'pred.output["y"]' in text
    target.write_text(text, encoding="utf-8")
    from epigram.check.engine import run_check

    result = run_check(root, full=True)
    assert not [d for d in result.diagnostics if d.severity == "error" and d.code != "F601"], result.diagnostics
    h = PipelineHarness(root)
    with TestClient(h.app) as c:
        key = h.key(c)
        r = c.post("/classify", json={"x": [0.5, -1.0, 0.25, 2.0]}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200, r.text
        assert len(r.json()["output"]["y"]) == 3 and r.json()["cost_usd"] == pytest.approx(0.001)


def test_generate_predict_python_and_http_placeholders(root):
    _, text, data = plan_predict(root, "score/[kind]", "scorer")
    assert data["model_kind"] == "python" and data["path"] == "/score/{kind}"
    assert "class ScoreIn(BaseModel)" in text and "kind: str" in text
    assert "ctx.model.predict(req.model_dump())" in text and "ScoreOut.model_validate(pred.output)" in text
    _, _, data = plan_predict(root, "ocr", "ocr")
    assert data["model_kind"] == "http"


def test_generate_predict_python_route_serves(root):
    target, text, _ = plan_predict(root, "score", "scorer")
    target.write_text(text, encoding="utf-8")
    h = PipelineHarness(root)
    with TestClient(h.app) as c:
        key = h.key(c)
        r = c.post("/score", json={"text": "ok"}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200, r.text
        assert r.json()["output"] == {"label": "OK"} and r.json()["cost_usd"] == pytest.approx(0.002)


def test_generate_predict_refusals(root, tmp_path):
    with pytest.raises(CliError, match="F404: model 'fast' is a language model"):
        plan_predict(root, "x", "fast")
    with pytest.raises(CliError, match="no model 'nope'"):
        plan_predict(root, "x", "nope")
    with pytest.raises(CliError, match="invalid route path"):
        plan_predict(root, "bad path!", "clf")
    llm_only = write_app(tmp_path / "llm", TOML.split("[models.clf]")[0], {})
    with pytest.raises(CliError, match="no onnx, python"):
        plan_predict(llm_only, "x")


def test_generate_predict_cli_dry_run(root):
    res = subprocess.run([EPIGRAM, "--json", "generate", "predict", "score", "--model", "scorer", "--dry-run"],
                         cwd=root, capture_output=True, text=True, timeout=120, check=False, env=dict(os.environ))
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)["data"]
    assert data["dry_run"] is True and data["kind"] == "predict" and data["model"] == "scorer"
    assert not (root / "app/routes/score.py").exists()


def test_mcp_generate_predict(root):
    ctx = tools.Context(root)
    out = tools.epigram_generate(ctx, {"kind": "predict", "name": "score", "model": "scorer"})
    assert out["dry_run"] is True and out["files"][0]["path"] == "app/routes/score.py"
    with pytest.raises(tools.ToolError, match="language model"):
        tools.epigram_generate(ctx, {"kind": "predict", "name": "x", "model": "fast"})


def test_mcp_epigram_models(root):
    (root / "app/routes/score.py").write_text(plan_predict(root, "score", "scorer")[1], encoding="utf-8")
    out = tools.epigram_models(tools.Context(root), {})
    by = {m["name"]: m for m in out["models"]}
    assert [m["name"] for m in out["models"]] == ["clf", "fast", "ocr", "scorer"]
    assert by["fast"]["kind"] == "llm" and by["fast"]["pricing"]["form"] == "token"
    assert by["scorer"]["kind"] == "python" and by["scorer"]["entry"] == "app.ml.scorer:Scorer"
    assert by["scorer"]["pricing"] == {"form": "per_call", "price_per_call": 0.002}
    assert by["scorer"]["routes"] == [{"method": "POST", "path": "/score", "kind": "predict"}]
    assert by["ocr"]["kind"] == "http" and by["ocr"]["pricing"] == {"form": "per_unit", "price_per_unit": 0.01,
                                                                      "unit": "image"}
    assert by["clf"]["kind"] == "onnx"
    if _ort_available():
        assert [s["name"] for s in by["clf"]["tensors"]["inputs"]] == ["x"]
        assert by["clf"]["tensors"]["outputs"][0] == {"name": "y", "dtype": "float32", "shape": [-1, 3]}
    else:
        assert "tensors_error" in by["clf"]
    assert tools.epigram_models(tools.Context(root), {"name": "scorer"})["models"][0]["name"] == "scorer"
    with pytest.raises(tools.ToolError, match="no model 'nope'"):
        tools.epigram_models(tools.Context(root), {"name": "nope"})


def test_mcp_epigram_models_unloadable_onnx(root):
    (root / "models/clf.onnx").write_bytes(b"not a model")
    [m] = tools.epigram_models(tools.Context(root), {"name": "clf"})["models"]
    assert "tensors" not in m and m["tensors_error"]


def test_epigram_models_listed_read_only():
    tool = tools.BY_NAME["epigram_models"]
    assert tool.writes is False and "tensor" in tool.description


def test_epigram_costs_includes_per_call_cost(root):
    """M8 exit row: a per-call priced python model's cost shows in `epigram costs` (cost_usd of usage_daily)."""
    target, text, _ = plan_predict(root, "score", "scorer")
    target.write_text(text, encoding="utf-8")
    h = PipelineHarness(root)
    with TestClient(h.app) as c:
        key = h.key(c)
        for _ in range(3):
            assert c.post("/score", json={"text": "a"}, headers={"Authorization": f"Bearer {key}"}).status_code == 200
    res = subprocess.run([EPIGRAM, "--json", "--profile", "test", "costs", "--by", "model"], cwd=root,
                         capture_output=True, text=True, timeout=120, check=False,
                         env={**os.environ, "EPIGRAM__STORAGE__PATH": str(root / "epigram-data")})
    assert res.returncode == 0, res.stderr
    rows = {r["model"]: r for r in json.loads(res.stdout)["data"]["rows"]}
    assert rows["scorer"]["requests"] == 3 and rows["scorer"]["cost_usd"] == pytest.approx(0.006)
