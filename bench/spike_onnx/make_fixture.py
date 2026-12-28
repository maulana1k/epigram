"""Spike: build a tiny deterministic 2-layer ONNX model and reference outputs.

Model: y = relu(x @ W1 + b1) @ W2 + b2, x: float32 [N, 4], y: float32 [N, 3], N dynamic.
Weights and inputs come from closed-form formulas (no RNG), so the C spike can rebuild the inputs.

Writes into the output directory (default: ./build):
  tiny_mlp.onnx           the model
  ref_<n>.bin             float32 little-endian expected outputs for batch n (numpy reference)
Also cross-checks the numpy reference against the onnxruntime Python API.

Run with the spike venv only: .venv-spike/bin/python -I make_fixture.py [outdir]
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

IN, HID, OUT = 4, 8, 3
BATCHES = (1, 8, 32)
OPSET = 17
IR_VERSION = 8


def weights() -> dict[str, np.ndarray]:
    w1 = np.array([[((i * 7 + j * 3) % 11 - 5) / 10.0 for j in range(HID)] for i in range(IN)], np.float32)
    b1 = np.array([(j % 3 - 1) / 20.0 for j in range(HID)], np.float32)
    w2 = np.array([[((i * 5 + j * 2) % 9 - 4) / 8.0 for j in range(OUT)] for i in range(HID)], np.float32)
    b2 = np.array([0.25, -0.5, 0.125], np.float32)
    return {"W1": w1, "b1": b1, "W2": w2, "b2": b2}


def inputs(n: int) -> np.ndarray:
    # Same formula as make_input() in spike.c.
    x = np.empty((n, IN), np.float32)
    for r in range(n):
        for c in range(IN):
            x[r, c] = np.float32(((r * 13 + c * 7) % 17 - 8) / 4.0)
    return x


def reference(x: np.ndarray, w: dict[str, np.ndarray]) -> np.ndarray:
    h = np.maximum(x @ w["W1"] + w["b1"], np.float32(0))
    return (h @ w["W2"] + w["b2"]).astype(np.float32)


def build_model(w: dict[str, np.ndarray]) -> onnx.ModelProto:
    nodes = [
        helper.make_node("MatMul", ["x", "W1"], ["h0"]),
        helper.make_node("Add", ["h0", "b1"], ["h1"]),
        helper.make_node("Relu", ["h1"], ["h2"]),
        helper.make_node("MatMul", ["h2", "W2"], ["y0"]),
        helper.make_node("Add", ["y0", "b2"], ["y"]),
    ]
    graph = helper.make_graph(
        nodes,
        "tiny_mlp",
        [helper.make_tensor_value_info("x", TensorProto.FLOAT, ["N", IN])],
        [helper.make_tensor_value_info("y", TensorProto.FLOAT, ["N", OUT])],
        initializer=[numpy_helper.from_array(v, k) for k, v in w.items()],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", OPSET)], producer_name="epigram-t56")
    model.ir_version = IR_VERSION
    onnx.checker.check_model(model, full_check=True)
    return model


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent / "build")
    out.mkdir(parents=True, exist_ok=True)
    w = weights()
    model = build_model(w)
    path = out / "tiny_mlp.onnx"
    path.write_bytes(model.SerializeToString())  # deterministic bytes for fixed inputs

    import onnxruntime as ort

    sess = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    for n in BATCHES:
        ref = reference(inputs(n), w)
        (out / f"ref_{n}.bin").write_bytes(ref.astype("<f4").tobytes())
        got = sess.run(["y"], {"x": inputs(n)})[0]
        diff = float(np.max(np.abs(got - ref)))
        print(f"batch {n:>2}: numpy vs onnxruntime-python max abs diff {diff:.3g}")
        if diff > 1e-5:
            return 1
    print(f"wrote {path} ({path.stat().st_size} bytes), onnx {onnx.__version__}, ort {ort.__version__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
