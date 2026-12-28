"""M8 checks through `epigram check`: F403 and F404 for `@predict` (model as its first positional argument), F208
for python model entries (static, default check), and stage `models` (`--full`) with F209 against the fixture ONNX
models. The F209 tests load the real engine and are skipped without the onnxruntime wheel.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from _harness import write_app
from epigram.check.engine import run_check
from epigram.check.models_stage import onnx_info

# These projects declare an ONNX model; without the onnxruntime wheel their config is invalid (F113).
pytestmark = pytest.mark.skipif(importlib.util.find_spec("onnxruntime") is None, reason="needs epigram[onnx]")

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "onnx"

BASE = """
edition = "2026"

[models.fast]
provider = "mock"
price_in_per_mtok = 0.0
price_out_per_mtok = 0.0

[models.clf]
provider = "onnx"
path = "models/clf.onnx"
price_per_call = 0.001
threads = 1

[models.multi]
provider = "onnx"
path = "models/multi.onnx"
price_per_call = 0.001

[models.scorer]
provider = "python"
entry = "app.ml.scorer:Scorer"
price_per_call = 0.002
"""

SCORER = """
class Scorer:
    def load(self, config: dict) -> None:
        self.bias = 1.0

    def predict(self, batch: list) -> list:
        return [{"score": sum(item["values"]) + self.bias} for item in batch]
"""

GOOD = """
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


def _ort_available() -> bool:
    from epigram.errors import CoreError
    from epigram.models.onnx import find_library

    try:
        find_library()
    except CoreError:
        return False
    return True


needs_ort = pytest.mark.skipif(not _ort_available(), reason="onnxruntime wheel not installed (pip install epigram[onnx])")


def project(tmp_path: Path, routes: dict[str, str], toml: str = BASE) -> Path:
    root = write_app(tmp_path / "proj", toml, {"app/ml/__init__.py": "", "app/ml/scorer.py": SCORER, **routes})
    (root / "models").mkdir(exist_ok=True)
    (root / "models/clf.onnx").write_bytes((FIXTURES / "tiny_mlp.onnx").read_bytes())
    (root / "models/multi.onnx").write_bytes((FIXTURES / "multi_io.onnx").read_bytes())
    return root


def diags(root: Path, code: str, *, full: bool = False) -> list:
    return [d for d in run_check(root, full=full).diagnostics if d.code == code]


def test_predict_on_llm_model_is_f404_positional(tmp_path):
    route = GOOD.replace('@predict("clf"', '@predict("fast"')
    root = project(tmp_path, {"app/routes/classify.py": route})
    [d] = diags(root, "F404")
    assert d.file == "app/routes/classify.py" and "language model" in d.message and "'fast'" in d.message


def test_predict_unknown_model_is_f403_positional(tmp_path):
    route = GOOD.replace('@predict("clf"', '@predict("cfl"')
    root = project(tmp_path, {"app/routes/classify.py": route})
    [d] = diags(root, "F403")
    assert d.hint == "did you mean 'clf'?"


def test_predict_on_task_models_is_clean(tmp_path):
    keyword = GOOD.replace('@predict("clf"', '@predict(model="clf"')
    root = project(tmp_path, {"app/routes/classify.py": GOOD, "app/routes/kw.py": keyword})
    result = run_check(root)
    assert not [d for d in result.diagnostics if d.severity == "error"], result.diagnostics


def test_chat_on_onnx_model_is_f404(tmp_path):
    route = """
from epigram import Chat, Context, chat


@chat(model="clf")
async def post(req: Chat, ctx: Context):
    return ctx.model.stream(req.messages)
"""
    root = project(tmp_path, {"app/routes/chat.py": route})
    [d] = diags(root, "F404")
    assert "not a language model" in d.message


def test_f208_python_entry_checked_by_default(tmp_path):
    root = project(tmp_path, {"app/routes/classify.py": GOOD})
    assert diags(root, "F208") == []
    (root / "app/ml/scorer.py").write_text(SCORER.replace("def load", "def setup"), encoding="utf-8")
    [d] = diags(root, "F208")
    assert d.file == "app/ml/scorer.py" and "lacks load" in d.message
    toml = BASE.replace("app.ml.scorer:Scorer", "app.ml.missing:Scorer")
    (root / "epigram.toml").write_text(toml, encoding="utf-8")
    [d] = diags(root, "F208")
    assert "no module app.ml.missing" in d.message


def test_models_stage_skipped_by_default(tmp_path):
    root = project(tmp_path, {"app/routes/classify.py": GOOD})
    by_stage = {s.name: s.status for s in run_check(root).stages}
    assert by_stage["models"] == "skipped"


@needs_ort
def test_onnx_info_reads_signature():
    from epigram.config import ModelConfig

    info = onnx_info(FIXTURES, ModelConfig(provider="onnx", path=Path("multi_io.onnx"), price_per_call=0))
    assert [s["name"] for s in info["inputs"]] == ["x", "k", "c", "m"]
    assert info["outputs"][0]["name"] == "y" and info["batchable"] is True


@needs_ort
def test_f209_clean_route_passes_full(tmp_path):
    root = project(tmp_path, {"app/routes/classify.py": GOOD})
    result = run_check(root, full=True)
    assert {s.name: s.status for s in result.stages}["models"] == "ok"
    assert [d for d in result.diagnostics if d.code == "F209"] == []


@needs_ort
def test_f209_wrong_input_tensor_name(tmp_path):
    route = GOOD.replace('{"x": Tensor.of', '{"input": Tensor.of')
    root = project(tmp_path, {"app/routes/classify.py": route})
    found = diags(root, "F209", full=True)
    assert {d.message for d in found} == {
        "@predict handler post: model 'clf' has no input tensor 'input'",
        "@predict handler post: model 'clf' also needs input tensor(s) x",
    }
    assert all(d.file == "app/routes/classify.py" and d.line == 16 for d in found)
    assert "the model's tensors: x" in found[0].hint
    stages = {s.name: s.status for s in run_check(root, full=True).stages}
    assert stages["models"] == "failed"


@needs_ort
def test_f209_wrong_output_tensor_name(tmp_path):
    route = GOOD.replace('pred.output["y"]', 'pred.output["scores"]')
    root = project(tmp_path, {"app/routes/classify.py": route})
    [d] = diags(root, "F209", full=True)
    assert d.message == "@predict handler post: model 'clf' has no output tensor 'scores'" and d.line == 17


@needs_ort
def test_f209_single_value_for_multi_input_model(tmp_path):
    route = GOOD.replace('"clf"', '"multi"').replace('{"x": Tensor.of([req.x])}', "Tensor.of([req.x])")
    root = project(tmp_path, {"app/routes/classify.py": route})
    [d] = diags(root, "F209", full=True)
    assert "takes 4 input tensors" in d.message


@needs_ort
def test_f209_runtime_mapping_not_reported(tmp_path):
    route = GOOD.replace('{"x": Tensor.of([req.x])}', "{name: Tensor.of([req.x]) for name in ['x']}")
    root = project(tmp_path, {"app/routes/classify.py": route})
    assert diags(root, "F209", full=True) == []


@needs_ort
def test_f209_checks_onnx_fallback_models(tmp_path):
    toml = BASE.replace('price_per_call = 0.001\nthreads = 1', 'price_per_call = 0.001\nthreads = 1\nfallback = ["multi"]')
    root = project(tmp_path, {"app/routes/classify.py": GOOD}, toml)
    found = diags(root, "F209", full=True)
    assert {d.message for d in found} == {"@predict handler post: model 'multi' also needs input tensor(s) k, c, m"}


def test_models_stage_skipped_when_model_cannot_load(tmp_path):
    root = project(tmp_path, {"app/routes/classify.py": GOOD})
    (root / "models/clf.onnx").write_bytes(b"not an onnx model")
    result = run_check(root, full=True)
    assert {s.name: s.status for s in result.stages}["models"] == "skipped"
    assert [d for d in result.diagnostics if d.code == "F209"] == []
