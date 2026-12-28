"""Generate the ONNX test models for the ONNX engine.

Every weight and test input comes from a closed-form formula (no RNG, no real data), so the C++ tests
(core/tests/onnx_test.cpp) and the Python tests (tests/unit/test_onnx_model.py) recompute the expected outputs
without NumPy. Opset 17 and IR version 8 are pinned, so the bytes are deterministic for a given onnx version.

Needs the dev-only `onnx` package (1.24.0 was used), not part of any epigram extra:

    .venv/bin/python tests/fixtures/onnx/make_fixtures.py          # rewrite the .onnx files
    .venv/bin/python tests/fixtures/onnx/make_fixtures.py --check  # exit 1 if a file is stale

Models (N is a dynamic batch dimension):
    tiny_mlp.onnx        x float32 [N, 4] -> y float32 [N, 3]; y = relu(x @ W1 + b1) @ W2 + b2 (hidden 8)
    tiny_mlp_fixed.onnx  the same model with x [1, 4] and y [1, 3]: not batchable (one item per call)
    multi_io.onnx        x float32 [N, 4], k int64 [N, 2], c int32 [N, 1], m bool [N, 1] ->
                         y float32 [N, 3] (tiny_mlp), k2 = k * 2, c1 = c + 1, mn = not m
    rowsum.onnx          x float32 [N, L] -> s float32 [N, 1]; s = sum of each row (L dynamic too)
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

IN, HID, OUT = 4, 8, 3
OPSET = 17
IR_VERSION = 8
HERE = Path(__file__).parent


def weights() -> dict[str, np.ndarray]:
    # Same formulas as the spike fixture (bench/spike_onnx) and as mlp_ref() in the tests.
    w1 = np.array([[((i * 7 + j * 3) % 11 - 5) / 10.0 for j in range(HID)] for i in range(IN)], np.float32)
    b1 = np.array([(j % 3 - 1) / 20.0 for j in range(HID)], np.float32)
    w2 = np.array([[((i * 5 + j * 2) % 9 - 4) / 8.0 for j in range(OUT)] for i in range(HID)], np.float32)
    b2 = np.array([0.25, -0.5, 0.125], np.float32)
    return {"W1": w1, "b1": b1, "W2": w2, "b2": b2}


def mlp_nodes() -> list[onnx.NodeProto]:
    return [
        helper.make_node("MatMul", ["x", "W1"], ["h0"]),
        helper.make_node("Add", ["h0", "b1"], ["h1"]),
        helper.make_node("Relu", ["h1"], ["h2"]),
        helper.make_node("MatMul", ["h2", "W2"], ["y0"]),
        helper.make_node("Add", ["y0", "b2"], ["y"]),
    ]


def finish(graph: onnx.GraphProto) -> onnx.ModelProto:
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", OPSET)], producer_name="epigram-t68")
    model.ir_version = IR_VERSION
    onnx.checker.check_model(model, full_check=True)
    return model


def vi(name: str, dtype: int, shape: list[object]) -> onnx.ValueInfoProto:
    return helper.make_tensor_value_info(name, dtype, shape)


def tiny_mlp(batch: object) -> onnx.ModelProto:
    w = weights()
    return finish(helper.make_graph(
        mlp_nodes(), "tiny_mlp", [vi("x", TensorProto.FLOAT, [batch, IN])], [vi("y", TensorProto.FLOAT, [batch, OUT])],
        initializer=[numpy_helper.from_array(v, k) for k, v in w.items()],
    ))


def multi_io() -> onnx.ModelProto:
    w = weights()
    consts = {
        "two": np.array(2, np.int64),
        "one": np.array(1, np.int32),
    }
    nodes = [
        *mlp_nodes(),
        helper.make_node("Mul", ["k", "two"], ["k2"]),
        helper.make_node("Add", ["c", "one"], ["c1"]),
        helper.make_node("Not", ["m"], ["mn"]),
    ]
    inits = [numpy_helper.from_array(v, k) for k, v in {**w, **consts}.items()]
    return finish(helper.make_graph(
        nodes, "multi_io",
        [vi("x", TensorProto.FLOAT, ["N", IN]), vi("k", TensorProto.INT64, ["N", 2]),
         vi("c", TensorProto.INT32, ["N", 1]), vi("m", TensorProto.BOOL, ["N", 1])],
        [vi("y", TensorProto.FLOAT, ["N", OUT]), vi("k2", TensorProto.INT64, ["N", 2]),
         vi("c1", TensorProto.INT32, ["N", 1]), vi("mn", TensorProto.BOOL, ["N", 1])],
        initializer=inits,
    ))


def rowsum() -> onnx.ModelProto:
    axes = numpy_helper.from_array(np.array([1], np.int64), "axes")
    node = helper.make_node("ReduceSum", ["x", "axes"], ["s"], keepdims=1)
    return finish(helper.make_graph(
        [node], "rowsum", [vi("x", TensorProto.FLOAT, ["N", "L"])], [vi("s", TensorProto.FLOAT, ["N", 1])],
        initializer=[axes],
    ))


MODELS = {
    "tiny_mlp.onnx": lambda: tiny_mlp("N"),
    "tiny_mlp_fixed.onnx": lambda: tiny_mlp(1),
    "multi_io.onnx": multi_io,
    "rowsum.onnx": rowsum,
}


def main(argv: list[str]) -> int:
    check = "--check" in argv
    stale = 0
    for name, build in MODELS.items():
        data = build().SerializeToString()
        path = HERE / name
        if check:
            if not path.exists() or path.read_bytes() != data:
                print(f"stale: {path}")
                stale += 1
        else:
            path.write_bytes(data)
            print(f"wrote {path} ({len(data)} bytes)")
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
