"""OnnxModel and library discovery. The engine tests load the real ONNX Runtime library from the
onnxruntime wheel (`epigram[onnx]`) and the fixture models in tests/fixtures/onnx; without the wheel they are skipped.
Expected values are recomputed from the fixture formulas in pure Python (see tests/fixtures/onnx/make_fixtures.py)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from typing import Any

import pytest
from epigram.config import ModelConfig
from epigram.errors import CoreError, HTTPError, UpstreamError
from epigram.models import onnx as onnx_mod
from epigram.models.onnx import OnnxModel, Prediction, Tensor, find_library

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "onnx"


def _library() -> str | None:
    try:
        return find_library()
    except CoreError:
        return None


LIB = _library()
needs_ort = pytest.mark.skipif(LIB is None, reason="onnxruntime wheel not installed (pip install epigram[onnx])")


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def cfg(model: str, **kw: Any) -> ModelConfig:
    return ModelConfig(provider="onnx", path=FIXTURES / model, price_per_call=0.002, threads=1, **kw)


def row(r: int) -> list[float]:
    return [((r * 13 + c * 7) % 17 - 8) / 4.0 for c in range(4)]


def mlp_ref(x: list[float]) -> list[float]:
    h = []
    for j in range(8):
        acc = sum(x[i] * (((i * 7 + j * 3) % 11 - 5) / 10.0) for i in range(4)) + (j % 3 - 1) / 20.0
        h.append(max(acc, 0.0))
    b2 = [0.25, -0.5, 0.125]
    return [sum(h[j] * (((j * 5 + k * 2) % 9 - 4) / 8.0) for j in range(8)) + b2[k] for k in range(3)]


def close(a: list[float], b: list[float]) -> bool:
    return len(a) == len(b) and all(abs(x - y) <= 1e-5 for x, y in zip(a, b, strict=True))


# -- Tensor ----------------------------------------------------------


def test_tensor_of_nested_lists_roundtrip() -> None:
    t = Tensor.of([[1.5, -2.0], [3.0, 4.25]])
    assert t.shape == (2, 2) and t.dtype == "float32" and len(t.data) == 16
    assert t.tolist() == [[1.5, -2.0], [3.0, 4.25]]
    i = Tensor.of([[1, -2, 3]], dtype="int64")
    assert i.tolist() == [[1, -2, 3]] and len(i.data) == 24
    b = Tensor.of([True, False], dtype="bool")
    assert b.tolist() == [True, False] and b.data == b"\x01\x00"


def test_tensor_of_bytes_and_shape() -> None:
    t = Tensor.of(Tensor.of([1, 2, 3, 4], dtype="int32").data, dtype="int32", shape=(2, 2))
    assert t.tolist() == [[1, 2], [3, 4]]
    with pytest.raises(ValueError):
        Tensor(b"\x00" * 3, (1,), "float32")
    with pytest.raises(ValueError):
        Tensor.of([[1.0], [2.0, 3.0]])
    with pytest.raises(ValueError):
        Tensor.of([1, 2], dtype="float16")
    with pytest.raises(ValueError):
        Tensor.of([2**40], dtype="int32")


def test_tensor_of_numpy() -> None:
    np = pytest.importorskip("numpy")
    t = Tensor.of(np.arange(6, dtype=np.float64).reshape(2, 3))
    assert t.shape == (2, 3) and t.dtype == "float32"
    assert t.tolist() == [[0.0, 1.0, 2.0], [3.0, 4.0, 5.0]]


# -- library discovery ----------------------------------------------------------------------------------------------


def test_find_library_explicit_missing_is_f113() -> None:
    with pytest.raises(CoreError) as ei:
        find_library("/nonexistent/libonnxruntime.dylib")
    assert ei.value.code == "NotFound" and "F113" in str(ei.value)


def test_find_library_not_installed_is_f113(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    with pytest.raises(CoreError) as ei:
        find_library()
    assert ei.value.code == "NotFound" and "F113" in str(ei.value) and "epigram[onnx]" in str(ei.value)


def test_version_key_prefers_highest() -> None:
    names = ["/x/libonnxruntime.1.4.0.dylib", "/x/libonnxruntime.1.32.0.dylib", "/x/libonnxruntime.so.1.30.1"]
    assert max(names, key=onnx_mod._version_key).endswith("1.32.0.dylib")


@needs_ort
def test_find_library_explicit_and_wheel_agree() -> None:
    assert LIB is not None and Path(LIB).is_file()
    assert find_library(LIB) == LIB


def test_missing_library_fails_start(monkeypatch: pytest.MonkeyPatch) -> None:
    m = OnnxModel("clf", cfg("tiny_mlp.onnx", onnx_library="/nonexistent/lib.dylib"))
    with pytest.raises(CoreError):
        run(m.start())
    assert not m.loaded and m.load_error and "F113" in m.load_error
    with pytest.raises(UpstreamError):
        run(m.predict([[0.0, 0.0, 0.0, 0.0]]))


# -- engine -------------------------------------------------------------------------------------------------------------


@needs_ort
def test_missing_model_not_found() -> None:
    m = OnnxModel("clf", cfg("does_not_exist.onnx"))
    with pytest.raises(CoreError) as ei:
        run(m.start())
    assert ei.value.code == "NotFound"


@needs_ort
def test_predict_single_item() -> None:
    async def go() -> tuple[Prediction, dict[str, Any] | None]:
        m = OnnxModel("clf", cfg("tiny_mlp.onnx"))
        await m.start()
        try:
            return await m.predict([row(3)]), m.info()
        finally:
            await m.aclose()

    p, info = run(go())
    assert info == {
        "inputs": [{"name": "x", "dtype": "float32", "shape": [-1, 4]}],
        "outputs": [{"name": "y", "dtype": "float32", "shape": [-1, 3]}],
        "batchable": True,
    }
    assert isinstance(p, Prediction) and p.model == "clf" and p.cost_usd == pytest.approx(0.002)
    assert list(p.output) == ["y"]
    y = p.output["y"]
    assert y.shape == (1, 3) and y.dtype == "float32"
    assert close(y.tolist()[0], mlp_ref(row(3)))


@needs_ort
def test_concurrent_predicts_are_micro_batched() -> None:
    async def go() -> tuple[list[Prediction], dict[str, Any]]:
        m = OnnxModel("clf", cfg("tiny_mlp.onnx", max_batch=32, max_wait_ms=20.0))
        await m.start()
        try:
            preds = await asyncio.gather(*(m.predict(Tensor.of([row(r)])) for r in range(32)))
            stats = m.stats()
            assert stats is not None
            return list(preds), stats
        finally:
            await m.aclose()

    preds, stats = run(go())
    for r, p in enumerate(preds):
        assert close(p.output["y"].tolist()[0], mlp_ref(row(r)))
    assert stats["items"] == 32 and stats["mean_batch"] > 1.0 and stats["queued"] == 0


@needs_ort
def test_multi_io_mapping_and_dtypes() -> None:
    async def go() -> Prediction:
        m = OnnxModel("multi", cfg("multi_io.onnx"))
        await m.start()
        try:
            return await m.predict({"x": [row(1)], "k": [[5, -7]], "c": [[41]], "m": [[True]]})
        finally:
            await m.aclose()

    p = run(go())
    assert list(p.output) == ["y", "k2", "c1", "mn"]
    assert close(p.output["y"].tolist()[0], mlp_ref(row(1)))
    assert p.output["k2"].dtype == "int64" and p.output["k2"].tolist() == [[10, -14]]
    assert p.output["c1"].dtype == "int32" and p.output["c1"].tolist() == [[42]]
    assert p.output["mn"].dtype == "bool" and p.output["mn"].tolist() == [[False]]


@needs_ort
def test_fixed_model_and_invalid_inputs() -> None:
    async def go() -> None:
        m = OnnxModel("fixed", cfg("tiny_mlp_fixed.onnx"))
        await m.start()
        try:
            assert m.info()["batchable"] is False  # type: ignore[index]
            p = await m.predict([row(0)])
            assert close(p.output["y"].tolist()[0], mlp_ref(row(0)))
            with pytest.raises(HTTPError) as ei:
                await m.predict([row(0), row(1)])  # dim 0 is fixed at 1
            assert ei.value.status == 422
            with pytest.raises(HTTPError):
                await m.predict([[1.0, 2.0]])  # wrong width
            with pytest.raises(HTTPError):
                await m.predict({"nope": [row(0)]})
            with pytest.raises(TypeError):
                await m.predict([row(0)], temperature=0.5)
        finally:
            await m.aclose()
        with pytest.raises(UpstreamError):
            await m.predict([row(0)])

    run(go())


@needs_ort
def test_multi_input_needs_mapping() -> None:
    async def go() -> None:
        m = OnnxModel("multi", cfg("multi_io.onnx"))
        await m.start()
        try:
            with pytest.raises(HTTPError):
                await m.predict([row(0)])
            with pytest.raises(HTTPError):
                await m.predict({"x": [row(0)]})  # missing k, c, m
        finally:
            await m.aclose()

    run(go())
